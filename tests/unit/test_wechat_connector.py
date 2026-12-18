import asyncio

from personal_ai.interfaces.wechat import WeChatConnector, WeChatInbound
from personal_ai.persistence.database import Store
from personal_ai.runtime import ModelTurn, RuntimeService, RuntimeStore


class EchoModel:
    async def send(self, messages, tools):
        prompt = [message.content for message in messages if message.role == 'user'][-1]
        return ModelTurn(text=f'已处理：{prompt}')


class Transport:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    async def send_text(self, chat_id, text, *, context_token, idempotency_key):
        self.calls.append((chat_id, text, context_token, idempotency_key))
        if self.error:
            raise self.error


def make_connector(tmp_path, transport):
    service = RuntimeService(RuntimeStore(Store(tmp_path / 'runtime.sqlite3')), EchoModel)
    return WeChatConnector(service, transport), service


def event(number, text):
    return WeChatInbound(str(number), 'owner', 'owner', text, context_token=f'ctx-{number}')


def test_binding_dedup_and_rebind_isolation(tmp_path):
    async def run():
        connector, service = make_connector(tmp_path, Transport())
        assert connector.receive(event(1, '你好')).status == 'rejected'
        first = connector.bind('owner', 'owner')
        assert connector.receive(event(1, '你好')).status == 'queued'
        assert connector.receive(event(1, '你好')).status == 'duplicate'
        assert connector.receive(WeChatInbound('1', 'owner', 'other', '越权')).status == 'rejected'
        assert connector.receive(WeChatInbound('2', 'owner', 'owner', '群聊', True)).status == 'rejected'
        assert await connector.unbind()
        connector.bind('owner', 'owner')
        assert connector.receive(event(2, '旧轮询'), generation=first).status == 'rejected'
        assert await connector.process_pending() == []
        await service.shutdown()

    asyncio.run(run())


def test_wechat_session_controls_accept_natural_language(tmp_path):
    async def run():
        connector, service = make_connector(tmp_path, Transport())
        connector.bind('owner', 'owner')
        for number, text in enumerate(('有哪些会话', '新建一个会话', '回到总会话'), 1):
            connector.receive(event(number, text))
        await connector.process_pending()
        await connector.process_pending()
        await connector.process_pending()
        assert connector.binding()['selection'] == 'main'
        assert connector._session_request('请帮我切换到总会话') == ('main', None)
        assert connector._session_request('微信上有哪些可用会话') == ('list', None)
        assert connector._session_request('打开会话 123') == ('select', '123')
        await service.shutdown()

    asyncio.run(run())


def test_fifo_and_switch_preserve_inputs_and_exclude_computer_reply(tmp_path):
    async def run():
        transport = Transport()
        connector, service = make_connector(tmp_path, transport)
        connector.bind('owner', 'owner')
        connector.receive(event(1, '第一条'))
        connector.receive(event(2, '第二条'))
        first, = await connector.process_pending()
        connector.receive(event(3, '/new'))
        connector.receive(event(4, '新会话'))
        await service.wait(first.task_id)
        second, new = await connector.process_pending()
        assert second.task_id == first.task_id != new.task_id
        await service.wait(first.task_id)
        await service.wait(new.task_id)
        await service.followup(first.task_id, '电脑上的私密内容')
        await service.wait(first.task_id)
        assert await connector.sync_replies() == 4
        assert await connector.sync_replies() == 0
        assert [call[2] for call in transport.calls] == ['ctx-1', 'ctx-2', 'ctx-3', 'ctx-4']
        first_reply, second_reply, _, new_reply = (call[1] for call in transport.calls)
        assert f'任务 #{first.task_id}' in first_reply and first_reply.endswith('已处理：第一条')
        assert f'任务 #{first.task_id}' in second_reply and second_reply.endswith('已处理：第二条')
        assert new_reply.endswith('已处理：新会话')
        await service.shutdown()

    asyncio.run(run())


def test_only_shared_sessions_can_be_selected_and_old_replies_are_not_sent(tmp_path):
    async def run():
        transport = Transport()
        connector, service = make_connector(tmp_path, transport)
        connector.bind('owner', 'owner')
        computer = await service.submit('只在电脑发起')
        await service.wait(computer.task_id)
        connector.receive(event(1, f'/resume {computer.session_id}'))
        assert connector.binding()['task_id'] is None
        connector.share_session(computer.task_id)
        connector.receive(event(2, f'/resume {computer.session_id}'))
        assert connector.binding()['task_id'] == computer.task_id
        assert await connector.sync_replies() == 2
        assert all('已处理：' not in call[1] for call in transport.calls)
        await service.shutdown()

    asyncio.run(run())


def test_uncertain_send_is_not_replayed_on_restart(tmp_path):
    async def run():
        connector, service = make_connector(tmp_path, Transport(TimeoutError()))
        connector.bind('owner', 'owner')
        connector.receive(event(1, '测试超时'))
        receipt, = await connector.process_pending()
        await service.wait(receipt.task_id)
        assert await connector.sync_replies() == 0
        transport = Transport()
        recovered = WeChatConnector(service, transport)
        assert recovered.outbound()[0]['status'] == 'unknown'
        assert await recovered.sync_replies() == 0
        assert transport.calls == []
        await service.shutdown()

    asyncio.run(run())


def test_wechat_round_cannot_merge_computer_steering_into_outbound_reply(tmp_path):
    async def run():
        connector, service = make_connector(tmp_path, Transport())
        connector.bind('owner', 'owner')
        connector.receive(event(1, '微信当前轮'))
        receipt, = await connector.process_pending()

        class Ready:
            steering_ready = True

            def steer(self, *_):
                raise AssertionError('电脑补充不得并入正在等待微信回复的这一轮')

        service._steering_adapters[receipt.task_id] = Ready()
        assert not service.steer(receipt.task_id, 'addition', '电脑补充')
        assert not service.status(receipt.task_id).get('steering_ready')
        service._steering_adapters.pop(receipt.task_id)
        await service.wait(receipt.task_id)

    asyncio.run(run())


def test_shared_text_order_restart_switch_and_unbind(tmp_path):
    async def run():
        transport = Transport()
        connector, service = make_connector(tmp_path, transport)
        connector.bind('owner', 'owner')
        connector.receive(event(1, '微信一'))
        connector.receive(event(2, '微信二'))
        first, = await connector.process_pending()
        task = first.task_id
        assert service.shared_session(task)
        service.runtime.inputs.enqueue(task, 'desktop', '电脑三')
        connector.receive(event(3, '微信四'))
        connector.receive(event(4, '/new'))
        await service.wait(task)
        await service.shutdown()

        connector, service = make_connector(tmp_path, transport)
        await service.dispatch_inputs(lambda _: None)
        assert [row['source'] for row in service.runtime.inputs.pending(task)] == ['external', 'local', 'external']
        assert connector.receive(event(3, '微信四')).status == 'duplicate'
        await connector.sync_replies()
        queued = {call[2]: call for call in transport.calls if call[1].startswith('已排队')}
        assert set(queued) == {'ctx-2', 'ctx-3'}
        assert all('总会话' in call[1] for call in queued.values())
        second, = await connector.process_pending()
        assert second.task_id == task
        await service.wait(task)
        assert await connector.process_pending() == []
        await service.dispatch_inputs(lambda _: None)
        await service.wait(task)
        fourth, = await connector.process_pending()
        assert fourth.task_id == task
        await service.wait(task)
        assert [m.content for m in service.runtime.messages(first.session_id) if m.role == 'user'] == [
            '微信一', '微信二', '电脑三', '微信四']
        await connector.sync_replies()
        replies = [call for call in transport.calls if '已处理：' in call[1]]
        assert [call[2] for call in replies] == ['ctx-1', 'ctx-2', 'ctx-3']
        assert sum(call[1].startswith('已排队') for call in transport.calls) == 2
        assert all(call[3] != queued[call[2]][3] for call in replies if call[2] in queued)
        assert all('电脑三' not in call[1] for call in transport.calls)
        connector.receive(event(5, '/resume ' + str(first.session_id)))
        connector.receive(event(6, '解绑后不得执行'))
        service.runtime.inputs.enqueue(task, 'desktop2', '保留电脑输入')
        assert len(service.runtime.inputs.pending(task)) == 2
        await connector.unbind()
        assert not service.shared_session(task)
        await service.dispatch_inputs(lambda _: None)
        await service.wait(task)
        assert not service.runtime.inputs.pending(task)
        assert service.runtime.messages(first.session_id)[-1].content == '已处理：保留电脑输入'
        assert await connector.sync_replies() == 0
        await service.shutdown()

    asyncio.run(run())


def test_grouped_session_list_disambiguates_without_disclosing_paths(tmp_path):
    async def run():
        transport = Transport()
        connector, service = make_connector(tmp_path, transport)
        connector.bind('owner', 'owner')
        paths = ['/private/one/论文', '/private/two/论文']
        tasks = [service.runtime.create_task('实验报告', session_name='实验报告') for _ in paths]
        for task_id, path in zip(tasks, paths, strict=True):
            service.runtime.create_session(task_id)
            with service.runtime.store.session() as db:
                db.execute('INSERT INTO runtime_project_sessions(task_id,directory) VALUES (?,?)', (task_id, path))
            connector.share_session(task_id)

        connector.receive(event(1, '切换到实验报告'))
        assert connector.binding()['selection'] == 'main'
        assert await connector.sync_replies() == 1
        text = transport.calls[0][1]
        assert '项目 · 论文（1）' in text and '项目 · 论文（2）' in text
        assert text.count('实验报告') == 2 and '/private/' not in text
        session_id = service.runtime.latest_session(tasks[1])['id']
        connector.receive(event(2, str(session_id)))
        assert connector.binding()['task_id'] == tasks[1]
        await service.shutdown()

    asyncio.run(run())


def test_uncertain_queue_notice_does_not_retry_or_suppress_final_reply(tmp_path):
    async def run():
        failing = Transport(TimeoutError())
        connector, service = make_connector(tmp_path, failing)
        connector.bind('owner', 'owner')
        connector.receive(event(1, '第一条'))
        connector.receive(event(2, '第二条'))
        assert await connector.sync_replies() == 0
        assert [call[2] for call in failing.calls] == ['ctx-2']

        transport = Transport()
        connector = WeChatConnector(service, transport)
        assert await connector.sync_replies() == 0
        issue, = connector.outbound()
        assert (issue['kind'], issue['status'], issue['source_id']) == ('queue', 'unknown', '2')
        for _ in range(2):
            receipt, = await connector.process_pending()
            await service.wait(receipt.task_id)
        assert await connector.sync_replies() == 2
        assert [call[2] for call in transport.calls] == ['ctx-1', 'ctx-2']
        assert transport.calls[-1][1].endswith('已处理：第二条')
        await service.shutdown()

    asyncio.run(run())


def test_unsharing_project_releases_queue_and_withholds_old_results(tmp_path):
    async def run():
        transport = Transport()
        connector, service = make_connector(tmp_path, transport)
        connector.bind('owner', 'owner')
        handle = await service.submit('电脑项目')
        await service.wait(handle.task_id)
        connector.share_session(handle.task_id)
        connector.receive(event(1, f'切换到 {handle.session_id}'))
        connector.receive(event(2, '该结果只留在电脑'))
        work, = await connector.process_pending()
        assert work.task_id == handle.task_id
        connector.receive(event(3, '撤回前排队'))
        assert service.runtime.inputs.has_pending(handle.task_id)
        assert await connector.unshare_session(handle.task_id)
        assert connector.binding()['selection'] == 'main'
        assert not service.runtime.inputs.has_pending(handle.task_id)
        await service.wait(handle.task_id)
        assert await connector.process_pending() == []
        assert await connector.sync_replies() == 1  # 已接收的会话切换确认
        assert all('该结果只留在电脑' not in call[1] for call in transport.calls)
        connector.share_session(handle.task_id)
        assert await connector.sync_replies() == 0
        assert '该结果只留在电脑' in [m.content for m in service.runtime.messages(handle.session_id)][-1]
        await service.shutdown()

    asyncio.run(run())


def test_failed_wechat_turn_gets_a_single_notice_in_original_context(tmp_path):
    from personal_ai.domain.calls import ModelAuthenticationError

    class RejectedModel:
        async def send(self, messages, tools):
            raise ModelAuthenticationError('private provider details')

    async def run():
        transport = Transport()
        service = RuntimeService(RuntimeStore(Store(tmp_path / 'runtime.sqlite3')), RejectedModel)
        connector = WeChatConnector(service, transport)
        connector.bind('owner', 'owner')
        try:
            connector.receive(event(1, '模型会拒绝的请求'))
            receipt, = await connector.process_pending()
            connector.receive(event(2, '新建会话'))
            await service.wait(receipt.task_id)
            assert await connector.sync_replies() == 2
            _, text, context, _ = transport.calls[0]
            assert text == f'任务 #{receipt.task_id} · 本轮执行失败。请在电脑端查看详情。'
            assert context == 'ctx-1'
            assert await connector.sync_replies() == 0
        finally:
            await service.shutdown()

    asyncio.run(run())


def test_numeric_messages_only_select_from_last_delivered_menu(tmp_path, monkeypatch):
    async def run():
        transport = Transport()
        connector, service = make_connector(tmp_path, transport)
        connector.bind('owner', 'owner')
        task = service.runtime.create_task('报告', session_name='V5 验收')
        session = service.runtime.create_session(task)
        connector.share_session(task)
        assert connector.receive(event(1, str(session))).status == 'queued'
        assert connector.binding()['selection'] == 'main'
        connector.receive(event(2, '/sessions'))
        await connector.sync_replies()
        assert f'#{session} V5 验收' in transport.calls[-1][1]
        recovered = WeChatConnector(service, transport)
        recovered.receive(event(3, str(session)))
        assert recovered.binding()['task_id'] == task
        recovered.receive(event(4, '回总会话'))
        recovered.receive(event(5, '切到 v5验收'))
        assert recovered.binding()['task_id'] == task
        recovered.receive(event(6, '回总会话'))
        recovered.receive(event(7, '有哪些会话'))
        await recovered.sync_replies()
        monkeypatch.setattr('personal_ai.interfaces.wechat.time', lambda: 10**11)
        assert recovered.receive(event(8, str(session))).status == 'queued'
        assert recovered.binding()['selection'] == 'main'
        await service.shutdown()

    asyncio.run(run())


def test_menu_rechecks_sharing_and_does_not_capture_normal_questions(tmp_path):
    async def run():
        transport = Transport()
        connector, service = make_connector(tmp_path, transport)
        connector.bind('owner', 'owner')
        task = service.runtime.create_task('不应再显示', session_name='不应再显示')
        session = service.runtime.create_session(task)
        connector.share_session(task)
        connector.receive(event(1, '/sessions'))
        await connector.sync_replies()
        await connector.unshare_session(task)
        connector.receive(event(2, str(session)))
        assert connector.binding()['selection'] == 'main'
        await connector.sync_replies()
        assert '未找到' in transport.calls[-1][1] and '不应再显示' not in transport.calls[-1][1]
        for i, text in enumerate(('继续写刚才的摘要', '打开文件看看', '为什么会话共享失败了'), 3):
            assert connector.receive(event(i, text)).status == 'queued'
        await service.shutdown()

    asyncio.run(run())


def test_status_is_local_and_old_delivery_issues_stay_with_old_binding(tmp_path):
    async def run():
        transport = Transport(TimeoutError())
        connector, service = make_connector(tmp_path, transport)
        connector.bind('owner', 'owner')
        task = service.runtime.create_task('本地测试')
        number = service.runtime.create_session(task)
        connector.share_session(task)
        connector.receive(event(1, '/sessions'))
        await connector.sync_replies()
        assert connector.outbound()[0]['status'] == 'unknown'
        assert connector.receive(event(2, str(number))).status == 'queued'
        assert connector.binding()['selection'] == 'main'
        transport.error = None
        connector.receive(event(3, '我在哪个会话？'))
        await connector.sync_replies()
        assert '微信排队 1 条' in transport.calls[-1][1] and '总会话' in transport.calls[-1][1]
        assert '本地测试' not in connector.status_text()
        await connector.unbind()
        assert connector.status_text() is None and connector.outbound() == []
        connector.bind('owner', 'owner')
        assert connector.outbound() == []
        assert '微信排队 0 条' in connector.status_text()
        await service.shutdown()

    asyncio.run(run())


def test_attachment_followup_requires_one_recent_file_and_explicit_instruction(tmp_path, monkeypatch):
    async def run():
        transport = Transport()
        connector, service = make_connector(tmp_path, transport)
        connector.bind('owner', 'owner')
        prepared = []

        def prepare(generation, name, selection):
            prepared.append(name)
            return ()

        connector.prepare_image = prepare

        def upload(number):
            return connector.receive(WeChatInbound(str(number), 'owner', 'owner', '', context_token='ctx',
                                     intake_notice='已保存到 Inbox · A.png', attachment=('image', 'A.png')))

        question = '用 DeepSeek 看这张图：描述颜色'
        assert upload(1).status == 'notice'
        assert connector.receive(event(2, question)).status == 'queued'
        assert connector.receive(event(2, question)).status == 'duplicate'
        first, = await connector.process_pending()
        await service.wait(first.task_id)
        assert prepared == ['A.png']
        assert service.runtime.messages(first.session_id)[0].content == '描述颜色'
        assert connector.receive(event(3, question)).status == 'notice'
        upload(4)
        connector.receive(event(5, '/new'))
        assert connector.receive(event(6, question)).status == 'notice'
        upload(7)
        assert connector.receive(WeChatInbound('8', 'owner', 'owner', question, context_token='ctx',
                                               quotes=('其他图片',))).status == 'notice'
        assert connector.receive(WeChatInbound('9', 'owner', 'owner', question, context_token='ctx',
                                               intake_notice='收到多个附件')).status == 'notice'
        upload(10)
        monkeypatch.setattr('personal_ai.interfaces.wechat.time', lambda: 10**11)
        assert connector.receive(event(11, question)).status == 'notice'
        assert await connector.process_pending() == [] and prepared == ['A.png']
        await service.shutdown()

    asyncio.run(run())


def test_separate_document_question_stays_local_until_approved(tmp_path):
    class Documents:
        def document_bytes(self, generation, name):
            assert name == '合同.pdf'
            return b'local document'

    async def run():
        connector, service = make_connector(tmp_path, Transport())
        connector.documents = Documents()
        connector.bind('owner', 'owner')
        connector.receive(WeChatInbound('1', 'owner', 'owner', '', context_token='ctx',
                          intake_notice='已保存到 Inbox · 合同.pdf', attachment=('document', '合同.pdf')))
        assert connector.receive(event(2, '读这份文档（图文）：检查条款')).status == 'notice'
        await connector.process_document()
        request, = connector.document_requests()
        assert request['question'] == '检查条款' and request['purpose'] == 'rich_layout_recognition'
        assert '待电脑确认上传 1 份' in connector.status_text()
        assert await connector.process_pending() == []
        await service.shutdown()

    asyncio.run(run())


def test_document_refusal_consumed_once_and_next_request_runs(tmp_path):
    class Documents:
        def document_bytes(self, generation, name):
            return b'local document'

    async def run():
        transport = Transport()
        connector, service = make_connector(tmp_path, transport)
        connector.documents = Documents()
        connector.bind('owner', 'owner')
        for n in (1,3):
            connector.receive(WeChatInbound(str(n), 'owner', 'owner', '', context_token='ctx',
                              intake_notice='已保存到 Inbox · 合同.pdf', attachment=('document','合同.pdf')))
            connector.receive(event(n+1, '读这份文档（图文）：检查条款'))
            request, = connector.document_requests()
            connector.decide_document(request['input_id'],approved=False)
            await connector.process_document()
            await connector.sync_replies()
            await connector.process_document()
            await connector.sync_replies()
        assert len([t for _,t,*_ in transport.calls if '拒绝上传' in t])==2
        assert not await connector.process_pending()
        await service.shutdown()
    asyncio.run(run())


def test_daily_late_reply_does_not_revive_on_reshare(tmp_path):
    async def run():
        transport = Transport()
        connector, service = make_connector(tmp_path, transport)
        started, release = asyncio.Event(), asyncio.Event()
        prompts = []
        async def answer(text, generation, session_id):
            prompts.append(text)
            started.set()
            await release.wait()
            return '回复' + text
        connector.daily_reply = answer
        connector.bind('owner','owner')
        await connector.share_daily_session(1)
        connector.receive(event(1, '旧请求'))
        connector.receive(event(2, '旧排队'))
        job = asyncio.create_task(connector.process_proactive())
        await asyncio.wait_for(started.wait(), 1)
        await connector.share_daily_session(None)
        await connector.share_daily_session(1)
        release.set()
        await job
        connector.receive(event(3, '新请求'))
        await connector.process_proactive()
        await connector.sync_replies()
        assert prompts == ['旧请求','新请求']
        replies = [call[1] for call in transport.calls]
        assert '回复新请求' in replies and '回复旧请求' not in replies
        await service.shutdown()
    asyncio.run(run())


def test_progress_query_does_not_dispatch_or_read_other_sessions(tmp_path):
    async def run():
        connector, service = make_connector(tmp_path, Transport())
        connector.bind('owner', 'owner')
        assert connector.receive(event(1,'你最近都学会了啥？')).status == 'notice'
        assert connector.receive(event(2,'哪些改进要我确认？')).status == 'notice'
        assert connector.receive(event(3,'最近审核情况怎么样？')).status == 'notice'
        assert await connector.process_pending() == []
        with connector.store.session() as db:
            replies = [row[0] for row in db.execute('SELECT text FROM wechat_private_inputs ORDER BY id')]
        assert '切换' in replies[0] and '切换' in replies[1] and '电脑' in replies[2]
        assert connector.receive(event(4,'帮我优化这段介绍')).status == 'queued'
        await service.shutdown()
    asyncio.run(run())


def test_task_status_query_and_title_hide_internal_directory():
    from personal_ai.interfaces.wechat import _session_title
    from personal_ai.rsi.queries import task_version_query
    assert _session_title('查看进度\n\n本轮项目目录：/private/abc。',70)=='查看进度'
    assert task_version_query('这个任务的新方法生效了吗？')
    assert not task_version_query('这个任务的新方法生效了吗？帮我修改')


def test_wechat_current_revision_queries_use_selected_session_only(tmp_path):
    async def run():
        connector, service = make_connector(tmp_path, Transport())
        connector.bind('owner', 'owner')
        task = await service.submit('当前任务')
        await service.wait(task.task_id)
        connector.share_session(task.task_id)
        for number, text in enumerate(('这次改进怎么样了？', '当前任务的优化进度'), 1):
            assert connector.receive(event(number, text)).status == 'notice'
        await service.shutdown()
    asyncio.run(run())


def test_wechat_revision_actions_require_local_confirmation(tmp_path):
    async def run():
        connector, service = make_connector(tmp_path, Transport())
        connector.bind('owner', 'owner')
        for n, text in enumerate(('继续技能修订793','审核技能修订 #793','启用技能优化793'),1):
            assert connector.receive(event(n,text)).status == 'notice'
        assert await connector.process_pending() == []
        with connector.store.session() as db:
            replies = [row[0] for row in db.execute('SELECT text FROM wechat_private_inputs ORDER BY id')]
        assert len(replies)==3 and all('电脑' in x and '793' not in x for x in replies)
        assert connector.receive(event(4,'继续优化这段介绍')).status == 'queued'
        await service.shutdown()
    asyncio.run(run())


def test_wechat_contextual_resume_is_not_a_new_task(tmp_path):
    async def run():
        connector, service = make_connector(tmp_path, Transport())
        connector.bind('owner', 'owner')
        assert connector.receive(event(1,'继续刚才的优化')).status == 'queued'
        assert connector.receive(event(2,'继续优化这段介绍')).status == 'queued'
        with connector.store.session() as db:
            rows = db.execute('SELECT status,text FROM wechat_private_inputs ORDER BY id').fetchall()
        assert rows[0][0] == 'queued' and rows[1][0] == 'queued'
        await service.shutdown()
    asyncio.run(run())


def test_wechat_resume_requires_sent_recent_progress(tmp_path, monkeypatch):
    async def run():
        transport = Transport()
        connector, service = make_connector(tmp_path, transport)
        connector.bind('owner', 'owner')
        task = await service.submit('当前任务')
        await service.wait(task.task_id)
        connector.share_session(task.task_id)
        connector.receive(event(1, f'切换到 {task.session_id}'))
        await connector.sync_replies()
        with connector.store.session() as db:
            db.executescript("""CREATE TABLE skill_package_candidates(id INTEGER, inputs TEXT);
                CREATE TABLE skill_package_revision_lineage(candidate INTEGER, superseded_by INTEGER);
                INSERT INTO skill_package_revision_lineage VALUES (1,2),(2,NULL);""")
            db.execute("INSERT INTO skill_package_candidates VALUES (2,json_object('origin',json_object('task_id',?)))", (task.task_id,))
        def progress(db, task_id, query, *, displayed):
            assert task_id == task.task_id
            displayed.append(2)
            return '进度'
        monkeypatch.setattr('personal_ai.interfaces.wechat.task_progress_text', progress)
        now = 1000
        monkeypatch.setattr('personal_ai.interfaces.wechat.time', lambda: now)
        for n, case in enumerate(('sent','expired','failed','intervening','switch','superseded'), 1):
            if case == 'superseded':
                connector.receive(event(99, f'切换到 {task.session_id}'))
            assert connector.receive(event(n*10,'你最近优化了什么？')).status == 'notice'
            now += 400
            transport.error = TimeoutError() if case == 'failed' else None
            await connector.sync_replies()
            if case == 'expired':
                now += 301
            if case == 'intervening':
                connector.receive(event(n*10+1, '有哪些会话'))
            if case == 'switch':
                connector.receive(event(n*10+1, '回到总会话'))
            if case == 'superseded':
                with connector.store.session() as db:
                    db.execute('UPDATE skill_package_revision_lineage SET superseded_by=3 WHERE candidate=2')
            assert connector.receive(event(n*10+2,'继续刚才的优化')).status == ('notice' if case == 'sent' else 'queued'), case
        await service.shutdown()
    asyncio.run(run())


def test_delivery_query_releases_reserved_input_for_followup(tmp_path):
    async def run():
        connector, service = make_connector(tmp_path, Transport())
        connector.bind('owner', 'owner')
        first = connector.receive(event(1, '先说一句'))
        handle, = await connector.process_pending()
        await service.wait(handle.task_id)
        await connector.sync_replies()
        connector.receive(event(2, '结果有没有发出去'))
        receipts = await connector.process_pending()
        assert receipts[0].status == 'notice'
        connector.receive(event(3, '继续补充一个要求'))
        followups = await connector.process_pending()
        assert followups[0].status == 'accepted'
        await service.wait(followups[0].task_id)
        await service.shutdown()

    asyncio.run(run())


def test_hub_only_lists_wechat_shared_work(tmp_path):
    async def run():
        transport = Transport()
        connector, service = make_connector(tmp_path, transport)
        connector.bind('owner', 'owner')
        for goal in ['电脑未共享资料', '准备读书清单']:
            task = await service.submit(goal)
            await service.wait(task.task_id)
        connector.share_session(task.task_id)
        for i, text in enumerate(['进入工作总会话', '查看工作进度', '回到日常聊天'], 1):
            connector.receive(event(i, text))
            await connector.sync_replies()
        replies = [r[1] for r in transport.calls]
        assert '工作总会话' in replies[0]
        assert '读书清单' in replies[1] and '电脑未共享' not in replies[1]
        assert '共享日常聊天' in replies[2]
        assert connector.binding()['selection'] == 'main'
        await service.shutdown()
    asyncio.run(run())


def test_work_control_requires_fresh_explicit_reply_and_visible_target(tmp_path):
    async def run():
        transport = Transport()
        connector, service = make_connector(tmp_path, transport)
        connector.bind('owner', 'owner')
        calls = []
        async def apply(generation, payload):
            calls.append(payload)
            return {'message': '处理完成'}
        connector.work_control = apply
        private = await service.submit('不共享的材料', start_paused=True)
        shared = await service.submit('共享的海报', start_paused=True)
        connector.share_session(shared.task_id)
        connector.receive(event(1, '继续工作'))
        await connector.sync_replies()
        assert '共享的海报' in transport.calls[-1][1] and '不共享' not in transport.calls[-1][1]
        assert not calls
        connector.receive(event(2, '确认操作 1-1'))
        await connector.process_pending()
        assert len(calls) == 1 and calls[0]['task_id'] == shared.task_id
        connector.receive(event(3, '确认操作 1-1'))
        connector.receive(event(4, '继续工作'))
        await connector.unshare_session(shared.task_id)
        connector.receive(event(5, '确认操作 4-1'))
        await connector.process_pending()
        assert len(calls) == 1 and service.status(private.task_id)['status'] == 'paused'
        await service.shutdown()
    asyncio.run(run())
