from fastapi.testclient import TestClient
import pytest

from personal_ai.interfaces.http.api import create_app
from personal_ai.runtime.context import ContextBudget

AUTH = {'Authorization': 'Bearer token'}


def test_fixed_daily_conversation_survives_restart_and_normal_reply_does_not_use_proactive_quota(tmp_path):
    state = tmp_path / 'state'
    inbox = tmp_path / 'inbox'
    state.mkdir()
    inbox.mkdir()
    calls = []
    async def runner(prompt):
        calls.append(prompt)
        return '继续聊架构。'
    def app():
        return create_app(state, inbox, 'token', runner=runner, context_budget=ContextBudget(20000, 1000), interval=60)
    with TestClient(app()) as client:
        assert client.get('/daily-chat', headers=AUTH).json()['messages'] == []
        assert client.put('/proactive-chat', headers=AUTH, json={'enabled': 'yes'}).status_code == 422
        assert client.put('/proactive-chat', headers=AUTH, json={'min_hours': 4, 'max_hours': 2}).status_code == 409
        assert client.put('/proactive-chat', headers=AUTH, json={'enabled': True}).status_code == 200
        assert client.post('/daily-chat', headers=AUTH, json={'prompt': '我最近在做个人助手'}).status_code == 200
        assert client.post('/daily-chat', headers=AUTH, json={'prompt': '读取这份材料', 'references': ['file.txt']}).status_code == 422
        history = client.get('/daily-chat', headers=AUTH).json()
        assert [item['role'] for item in history['messages']] == ['user', 'assistant']
        notice_target = history['messages'][-1]
        message_path = f'/daily-chat/{notice_target["id"]}'
        assert client.get(message_path, headers=AUTH).raise_for_status().json() == notice_target
        assert client.get(message_path).status_code == 401
        assert client.get('/daily-chat/999999', headers=AUTH).status_code == 404
        assert history['status']['generated_count'] == 0
    with TestClient(app()) as client:
        assert len(client.get('/daily-chat', headers=AUTH).json()['messages']) == 2
        response = client.post('/daily-chat', headers=AUTH, json={'prompt': '接着说'}).raise_for_status().json()
        assert len(response['messages']) == 4
        assert '我最近在做个人助手' in calls[-1]
        assert '接着说' in calls[-1]
        assert client.get('/daily-chat').status_code == 401


def test_daily_image_count_survives_restart_without_clipboard_files(tmp_path):
    from tempfile import TemporaryDirectory
    from pathlib import Path

    state, inbox = tmp_path / 'state', tmp_path / 'inbox'
    state.mkdir()
    inbox.mkdir()

    async def runner(prompt):
        assert '[Image #' not in prompt
        return '收到。'

    def app():
        return create_app(state, inbox, 'token', runner=runner, context_budget=ContextBudget(20000, 1000), interval=60)

    with TemporaryDirectory(prefix='outpost-clipboard-') as clipboard, TestClient(app(), headers=AUTH) as client:
        image = Path(clipboard) / 'fixture.png'
        import base64
        image.write_bytes(b'\x89PNG\r\n\x1a\n' + bytes(16))
        payload = {'prompt': '两张图', 'images': [{'path': str(image)}] * 2}
        assert client.post('/daily-chat', json=payload).status_code == 422
        image.write_bytes(base64.b64decode(
            'iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAIAAAD8GO2jAAAAKElEQVR4nO3NsQ0AAAzC'
            'MP5/un0CNkuZ41wybXsHAAAAAAAAAAAAxR4yw/wuPL6QkAAAAABJRU5ErkJggg=='))
        sent = client.post('/daily-chat', json=payload)
        assert sent.raise_for_status().json()['messages'][0]['image_count'] == 2
    with TestClient(app(), headers=AUTH) as client:
        user, reply = client.get('/daily-chat').raise_for_status().json()['messages']
        assert user['content'] == '两张图'
        assert user['image_count'] == 2 and reply['image_count'] == 0
        assert clipboard not in str(user)


@pytest.mark.parametrize('dispatched', [False, True])
def test_service_start_recovers_proactive_reservation(tmp_path, dispatched):
    from datetime import datetime, timedelta

    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    now = datetime.now().astimezone()
    records = ProactiveChatRecords(store, clock=lambda: now - timedelta(hours=4), interval=lambda low, high: low)
    records.configure(enabled=True)
    generation = records.reserve(now=now)
    assert generation is not None
    if dispatched:
        store.start_call('daily_chat', generation, 1, '', 'test', 'Chat')

    async def runner(prompt):
        pytest.fail('服务启动不得补发中断的主动聊天')

    with TestClient(create_app(tmp_path, inbox, 'token', runner=runner), headers=AUTH) as client:
        result = client.get('/daily-chat').raise_for_status().json()
        assert result['messages'] == []
        status = result['status']
        assert status['generated_count'] == int(dispatched)
        assert status['usage']['attempted_dispatches'] == int(dispatched)
        assert status['generations'][0]['status'] == 'interrupted'
        assert datetime.fromisoformat(status['next_due_at']) >= now + timedelta(hours=2)
        if dispatched:
            with store.session() as db:
                call, = store.usage(db, 'daily_chat', generation, reveal=True)['calls']
            assert call['stop_reason'] == 'interrupted'


def proactive_history(client):
    status = client.get('/proactive-chat').raise_for_status().json()
    entry = client.get('/proactive-chat/session').raise_for_status().json()
    history = client.get(f"/proactive-chat/session/{entry['id']}").raise_for_status().json()
    return history | {'status': status, 'session': entry}


def test_proactive_scheduler_preserves_duplicate_accounting_across_restart(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from time import monotonic, sleep

    from personal_ai.adapters.desktop import DesktopNotifications
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    store.configure_inbox(inbox, 'research')
    store.set_auto(inbox, True, daily_limit=4)
    clock = datetime(2026, 11, 30, 8, tzinfo=timezone.utc)
    monkeypatch.setattr('personal_ai.interfaces.http.api.ProactiveChatRecords', lambda database:
                        ProactiveChatRecords(database, clock=lambda: clock, interval=lambda low, high: low))
    notices = []
    desktop = DesktopNotifications(tmp_path, 8765)
    monkeypatch.setattr(desktop, 'proactive', notices.append)
    texts = iter(('聊聊架构？', ' 聊聊架构？\n', '聊聊测试？'))

    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        return next(texts)

    def app():
        return create_app(tmp_path, inbox, 'token', runner=runner, context_budget=ContextBudget(20000, 1000),
                          interval=0.05, desktop_notifications=desktop)

    def wait_for_generation(client, count):
        deadline = monotonic() + 3
        while True:
            result = proactive_history(client)
            status = result['status']
            if status['generated_count'] == count and status['generation_status'] == 'idle':
                return result
            assert monotonic() < deadline
            sleep(0.02)

    with TestClient(app(), headers=AUTH) as client:
        client.put('/proactive-chat', json={'enabled': True}).raise_for_status()
        client.get('/proactive-chat/session', params={'client': 'a' * 32, 'foreground': True}).raise_for_status()
        clock += timedelta(hours=2)
        first, = wait_for_generation(client, 1)['messages']
        clock += timedelta(hours=2)
        duplicate = wait_for_generation(client, 2)
        assert '最后一条助手消息的来源为 proactive' in prompts[-1]
        assert '换一个切入点' in prompts[-1]
        assert first['content'] in prompts[-1]
        assert duplicate['messages'] == [first]
        assert duplicate['status']['generations'][0]['error'] == 'duplicate_proactive_message'
        assert notices == []

    with TestClient(app(), headers=AUTH) as client:
        restored = wait_for_generation(client, 2)
        assert restored['messages'] == [first]
        assert restored['status']['usage']['attempted_dispatches'] == 2
        assert restored['status']['unanswered_count'] == 1
        assert datetime.fromisoformat(restored['status']['next_due_at']) == clock + timedelta(hours=2)
        assert notices == []

        clock += timedelta(hours=2)
        final = wait_for_generation(client, 3)
        assert [message['content'] for message in final['messages']] == ['聊聊架构？', '聊聊测试？']
        assert notices == [final['session']['id']]
        assert final['status']['usage']['attempted_dispatches'] == 3
        assert final['status']['pause_reason'] == 'unanswered'


@pytest.mark.parametrize(('ticket_status', 'write_failure', 'work_ends_during_failure'), [
    ('budget_paused', False, False), ('queued', False, False),
    ('budget_paused', True, False), ('queued', True, False),
    ('budget_paused', True, True),
])
@pytest.mark.usefixtures("legacy_personal_skills")
def test_proactive_scheduler_skips_due_chat_while_ticket_needs_attention(
        tmp_path, ticket_status, write_failure, work_ends_during_failure, monkeypatch):
    import asyncio
    from datetime import datetime, timedelta, timezone
    from sqlite3 import OperationalError
    from threading import Event
    from time import monotonic, sleep

    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords
    from personal_ai.skills.registry import BASELINE

    state, inbox = tmp_path / 'state', tmp_path / 'inbox'
    state.mkdir()
    inbox.mkdir()
    store = Store(state / 'tickets.sqlite3')
    store.configure_inbox(inbox, 'research')
    store.set_auto(inbox, True, daily_limit=5)
    store.ingest(str(inbox / 'sample.md'), 'fixture', '合成工单', BASELINE)
    if ticket_status == 'budget_paused':
        store.change(1, 'observed', 'running')
        store.change(1, 'running', 'budget_paused', draft='已保存的草稿', review_resume={
            'budget_pause': 'dispatch_budget_exhausted', 'stage': 'Review',
        })
    else:
        store.change(1, 'observed', 'queued')
    failed_once = Event()
    reserve = ProactiveChatRecords.reserve

    def reserve_with_transient_failure(records, *, now=None, has_runnable_work=False, source='proactive'):
        if write_failure and has_runnable_work and not failed_once.is_set():
            failed_once.set()
            if work_ends_during_failure:
                store.change(1, 'budget_paused', 'cancelled')
            raise OperationalError('temporary deferral write failure')
        return reserve(records, now=now, has_runnable_work=has_runnable_work, source=source)

    monkeypatch.setattr(ProactiveChatRecords, 'reserve', reserve_with_transient_failure)
    work_started = Event()
    calls = []

    async def runner(prompt):
        if '主动发起一条简短' not in prompt:
            work_started.set()
            await asyncio.Future()
        calls.append(prompt)
        return '今天想聊聊什么？'

    with TestClient(create_app(state, inbox, 'token', runner=runner,
                              context_budget=ContextBudget(20000, 1000), interval=0.05), headers=AUTH) as client:
        client.put('/proactive-chat', json={'enabled': True}).raise_for_status()
        if ticket_status == 'queued':
            assert work_started.wait(2)
        before = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
        with store.session() as db:
            db.execute('UPDATE proactive_chat_state SET last_user_at=?,next_due_at=? WHERE id=1', (before, before))
        deadline = monotonic() + 2
        while client.get('/proactive-chat').raise_for_status().json()['next_due_at'] == before:
            assert monotonic() < deadline
            sleep(0.02)
        assert calls == []
        blocked = client.get('/proactive-chat').raise_for_status().json()
        assert failed_once.is_set() == write_failure
        assert blocked['generated_count'] == blocked['usage']['attempted_dispatches'] == blocked['unanswered_count'] == 0
        assert datetime.fromisoformat(blocked['next_due_at']) > datetime.now(timezone.utc) + timedelta(hours=1)
        usage_before = client.get('/tickets/1').raise_for_status().json()['usage']
        cancelled = (client.get('/tickets/1') if work_ends_during_failure
                     else client.post('/tickets/1/cancel')).raise_for_status().json()
        assert cancelled['status'] == 'cancelled'
        assert cancelled['usage']['attempted_dispatches'] == usage_before['attempted_dispatches']
        if ticket_status == 'budget_paused':
            assert cancelled['draft'] == '已保存的草稿'
        sleep(0.2)
        assert calls == []
        with store.session() as db:
            db.execute('UPDATE proactive_chat_state SET next_due_at=? WHERE id=1', (before,))
        deadline = monotonic() + 2
        while not (messages := proactive_history(client)['messages']):
            assert monotonic() < deadline
            sleep(0.02)
        message, = messages
        assert message['source'] == 'proactive'
        assert len(calls) == 1


@pytest.mark.parametrize('write_failure', [False, True])
def test_due_proactive_chat_with_missing_credential_waits_for_next_interval(tmp_path, monkeypatch, write_failure):
    from datetime import datetime, timedelta, timezone
    from sqlite3 import OperationalError
    from time import monotonic, sleep

    from personal_ai.adapters.pi.profiles import ModelCatalog
    from personal_ai.adapters.pi.runner import PiRunner
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords

    state, inbox = tmp_path / 'state', tmp_path / 'inbox'
    state.mkdir()
    inbox.mkdir()
    store = Store(state / 'tickets.sqlite3')
    catalog = ModelCatalog.model_validate({'default': 'fixture', 'models': {'fixture': {
        'endpoint': 'fixture', 'base_url': 'https://fixture.example/v1', 'protocol': 'openai-completions',
        'credential_env': 'DAILY_FIXTURE_API_KEY', 'model': 'same-model',
        'context_window': 16000, 'max_output_tokens': 512,
    }}})
    monkeypatch.delenv('DAILY_FIXTURE_API_KEY', raising=False)
    runner = PiRunner(state, 'fixture', 'same-model', None)
    deferral_attempts = 0
    reserve = ProactiveChatRecords.reserve

    def reserve_with_transient_failure(records, **kwargs):
        nonlocal deferral_attempts
        if kwargs.get('has_runnable_work'):
            deferral_attempts += 1
            if write_failure and deferral_attempts == 1:
                raise OperationalError('temporary deferral write failure')
        return reserve(records, **kwargs)

    monkeypatch.setattr(ProactiveChatRecords, 'reserve', reserve_with_transient_failure)
    with TestClient(create_app(state, inbox, 'token', runner=runner, model_catalog=catalog,
                              interval=0.05), headers=AUTH) as client:
        client.put('/proactive-chat', json={'enabled': True, 'min_hours': 2, 'max_hours': 2}).raise_for_status()
        before = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
        with store.session() as db:
            db.execute('UPDATE proactive_chat_state SET last_user_at=?,next_due_at=? WHERE id=1', (before, before))
        deadline = monotonic() + 2
        while True:
            status = client.get('/proactive-chat').raise_for_status().json()
            if status['next_due_at'] != before or monotonic() >= deadline:
                break
            sleep(0.02)
        assert datetime.fromisoformat(status['next_due_at']) > datetime.now(timezone.utc) + timedelta(hours=1)
        assert deferral_attempts == 1 + write_failure
        assert status['generations'] == []
        assert status['generated_count'] == status['usage']['attempted_dispatches'] == 0


@pytest.mark.parametrize('action', [None, 'project', 'web'])
def test_pi_chat_limits_tools_and_retains_model_usage(tmp_path, action):
    import asyncio
    from datetime import datetime, timedelta, timezone
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import json
    from threading import Thread

    from personal_ai.adapters.pi.runner import PiRunner
    from personal_ai.application.proactive_chat import generate_proactive_chat
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords

    reply = action is not None
    target = 'https://example.com/guide' if action == 'web' else '~/fixture'
    prompt = f'读一下 {target} 并解释要点' if action == 'web' else f'去 {target} 看一下进度'
    state = tmp_path / 'state'
    agent = state / 'pi'
    agent.mkdir(parents=True)
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    sentinel = workspace / 'original.md'
    sentinel.write_text('不应读取或修改')
    now = [datetime(2026, 11, 27, 8, tzinfo=timezone.utc)]
    records = ProactiveChatRecords(Store(state / 'tickets.sqlite3'), clock=lambda: now[0],
                                   interval=lambda low, high: low)
    records.store.set_auto('/source', True, 'fixture', daily_limit=4)
    records.user_activity(content='我喜欢讨论软件结构')
    records.configure(enabled=True)
    now[0] += timedelta(hours=2)
    requests = []
    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass
        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0, 'model': 'fixture',
                     'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': '要不要聊聊模块边界？'},
                                  'finish_reason': 'stop'}],
                     'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}}
            if reply:
                chunk['choices'][0].update(delta={'role': 'assistant', 'tool_calls': [
                    {'index': 0, 'id': 'route-1', 'type': 'function', 'function': {
                        'name': 'route_work', 'arguments': json.dumps({'action': action, 'target': target})}}]},
                    finish_reason='tool_calls')
            self.wfile.write(f'data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n'.encode())
    with ThreadingHTTPServer(('127.0.0.1', 0), Endpoint) as endpoint:
        thread = Thread(target=endpoint.serve_forever, daemon=True)
        thread.start()
        (agent / 'models.json').write_text(json.dumps({'providers': {'fixture': {
            'api': 'openai-completions', 'baseUrl': f'http://127.0.0.1:{endpoint.server_port}/v1',
            'apiKey': 'fixture', 'models': [{'id': 'fixture', 'contextWindow': 16000, 'maxTokens': 512}],
        }}}))
        runner = PiRunner(state, 'fixture', 'fixture', None, session_cwd=workspace, replay_shell=True)
        try:
            if reply:
                inbox = tmp_path / 'inbox'
                inbox.mkdir()
                app = create_app(state, inbox, 'token', runner=runner, interval=60, launch_directory=workspace)
                with TestClient(app, headers=AUTH) as client:
                    result = client.post('/daily-chat', json={
                        'prompt': prompt, 'workspace_routing': True,
                    }).raise_for_status().json()
                    assert result['work_route'] == {'action': action, 'target': target}
                    assert result['usage']['reported_tokens'] == 15
                    assert client.get('/runtime/tasks').raise_for_status().json() == []
                message = result['message_id']
            else:
                routes = []
                message = asyncio.run(generate_proactive_chat(records, runner, model='fixture', work_routes=routes))
        finally:
            endpoint.shutdown()
            thread.join()
    assert message is not None
    request, = requests
    if reply:
        assert [tool['function']['name'] for tool in request['tools']] == ['route_work']
    else:
        assert not request.get('tools')
        assert routes == []
        assert records.get()['usage']['reported_tokens'] == 15
        assert records.get()['usage']['attempted_dispatches'] == 1
    assert request['max_completion_tokens'] == 512
    assert records.messages(proactive_session=not reply)[-1]['source'] == ('work_route' if reply else 'proactive')
    assert runner.session_cwd == workspace and runner.replay_shell
    assert sentinel.read_text() == '不应读取或修改'


def test_daily_reply_preserves_notification_and_pause_withdraws_it(tmp_path, monkeypatch):
    import asyncio
    from threading import Event

    from personal_ai.adapters.desktop import DesktopNotifications

    state, inbox = tmp_path / 'state', tmp_path / 'inbox'
    state.mkdir()
    inbox.mkdir()
    entered, withdrawn = Event(), Event()
    desktop = DesktopNotifications(state, 8765)
    monkeypatch.setenv('DBUS_SESSION_BUS_ADDRESS', 'test')
    async def send(number, title, command):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            withdrawn.set()
    monkeypatch.setattr(desktop, '_send', send)
    async def runner(prompt):
        return '继续聊。'
    with TestClient(create_app(state, inbox, 'token', runner=runner,
                              context_budget=ContextBudget(20000, 1000), interval=60,
                              desktop_notifications=desktop)) as client:
        async def queue_notification():
            desktop.proactive(1)
        client.portal.call(queue_notification)
        assert entered.wait(2)
        response = client.post('/daily-chat', headers=AUTH, json={'prompt': '我回来了'})
        assert response.status_code == 200
        assert not withdrawn.is_set()
        assert response.json()['messages'][-1]['content'] == '继续聊。'
        assert client.put('/proactive-chat', headers=AUTH, json={'paused': True}).status_code == 200
        assert withdrawn.wait(2)


@pytest.mark.parametrize(('endpoint', 'settings', 'reason', 'write_failure'), [
    pytest.param(None, None, 'system_resumed', True,
                 id='suspend-with-temporary-write-failure'),
    (None, None, 'system_resumed', False),
    ('/proactive-chat', {'paused': True}, 'interrupted', False),
    ('/proactive-chat', {'enabled': False}, 'interrupted', False),
    ('/proactive-chat', {'min_hours': 3, 'max_hours': 3}, 'interrupted', False),
    ('/daily-chat/memories/sharing', {'enabled': False}, 'interrupted', False),
    ('/runtime/tasks', {'prompt': '处理工作任务'}, 'interrupted', False),
    ('/runtime/tasks/1/followup', {'prompt': '继续工作任务'}, 'interrupted', False),
])
def test_suspend_or_settings_change_cancels_inflight_proactive_call(tmp_path, monkeypatch, endpoint, settings, reason,
                                                            write_failure):
    import asyncio
    from datetime import datetime, timedelta, timezone
    from threading import Event
    from types import SimpleNamespace

    from personal_ai.persistence.database import Store
    from personal_ai.runtime import ModelTurn, RuntimeService, RuntimeStore

    state, inbox = tmp_path / 'state', tmp_path / 'inbox'
    state.mkdir()
    inbox.mkdir()
    store = Store(state / 'tickets.sqlite3')
    store.set_auto(inbox, True, daily_limit=5)
    started, cancelled = Event(), Event()
    finish_call = Store.finish_call
    generation_states_on_commit = []

    def check_finish_call(store, call_id, reason, *args, **kwargs):
        finish_call(store, call_id, reason, *args, **kwargs)
        if reason == "cancelled":
            with store.session() as db:
                generation_states_on_commit.append(db.execute(
                    "SELECT status FROM daily_chat_generations WHERE id=1").fetchone()[0])

    monkeypatch.setattr(Store, "finish_call", check_finish_call)
    clock_offset = 0
    failed_write = Event()
    if write_failure:
        from sqlite3 import OperationalError

        from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords

        restart = ProactiveChatRecords.restart

        def restart_once(records, *, after_suspend=False):
            if after_suspend and not failed_write.is_set():
                failed_write.set()
                raise OperationalError('temporary reschedule write failure')
            return restart(records, after_suspend=after_suspend)

        monkeypatch.setattr(ProactiveChatRecords, 'restart', restart_once)
    monkeypatch.setattr('personal_ai.persistence.repositories.proactive_chat.time', SimpleNamespace(
        CLOCK_BOOTTIME=7, monotonic=lambda: 100, clock_gettime=lambda _: 100 + clock_offset))

    async def runner(prompt):
        if '请自然地回复' in prompt:
            return '继续聊天。'
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    class TaskAdapter:
        async def send(self, messages, tools):
            return ModelTurn(text='工作任务完成。')

    runtime_service = RuntimeService(RuntimeStore(store), TaskAdapter)
    if endpoint == '/runtime/tasks/1/followup':
        task_id = runtime_service.runtime.create_task('工作任务')
        session_id = runtime_service.runtime.create_session(task_id)
        runtime_service.runtime.complete_reply(task_id, session_id, '工作任务完成。', turn_detail={})
    with TestClient(create_app(state, inbox, 'token', runner=runner, interval=0.05, runtime_service=runtime_service,
                              context_budget=ContextBudget(20000, 1000)), headers=AUTH) as client:
        if endpoint == '/daily-chat/memories/sharing':
            client.put(endpoint, json={'enabled': True}).raise_for_status()
        client.put('/proactive-chat', json={'enabled': True}).raise_for_status()
        before = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
        with store.session() as db:
            db.execute('UPDATE proactive_chat_state SET last_user_at=?,next_due_at=? WHERE id=1', (before, before))
        assert started.wait(2)
        if endpoint is None:
            clock_offset = 5
        elif endpoint.startswith('/runtime/'):
            assert client.post(endpoint, json=settings).status_code == 202
        else:
            client.put(endpoint, json=settings).raise_for_status()
        assert cancelled.wait(2)
        assert failed_write.is_set() == write_failure
        history = client.get('/daily-chat').raise_for_status().json()
        status = history['status']
        assert history['messages'] == []
        assert status['generated_count'] == status['usage']['attempted_dispatches'] == 1
        assert generation_states_on_commit == ['interrupted']
        assert status['usage']['unreported_dispatches'] == 1
        assert status['generations'][0]['status'] == 'interrupted'
        assert status['generations'][0]['error'] == reason
        assert status['generation_status'] == 'idle'
        response = client.post('/daily-chat', json={'prompt': '我回来了'}).raise_for_status().json()
        assert response['messages'][-1]['content'] == '继续聊天。'


def test_suspend_withdraws_pending_proactive_notification_only(tmp_path, monkeypatch):
    import asyncio
    from threading import Event
    from types import SimpleNamespace

    from personal_ai.adapters.desktop import DesktopNotifications

    state, inbox = tmp_path / 'state', tmp_path / 'inbox'
    state.mkdir()
    inbox.mkdir()
    clock_read, proactive_started, task_started, withdrawn = Event(), Event(), Event(), Event()
    clocks = (100, 100)

    def boottime(_):
        clock_read.set()
        return clocks[1]

    monkeypatch.setattr('personal_ai.persistence.repositories.proactive_chat.time', SimpleNamespace(
        CLOCK_BOOTTIME=7, monotonic=lambda: clocks[0], clock_gettime=boottime))
    desktop = DesktopNotifications(state, 8765)
    monkeypatch.setenv('DBUS_SESSION_BUS_ADDRESS', 'test')

    async def send(number, title, command):
        is_proactive = command == 'proactive-chat-open'
        (proactive_started if is_proactive else task_started).set()
        try:
            await asyncio.Event().wait()
        finally:
            if is_proactive:
                withdrawn.set()

    monkeypatch.setattr(desktop, '_send', send)
    with TestClient(create_app(state, inbox, 'token', interval=0.05, desktop_notifications=desktop)) as client:
        assert clock_read.wait(2)

        async def queue_notices():
            desktop.proactive(1)
            desktop.finished({'task_id': 2, 'status': 'completed'})

        client.portal.call(queue_notices)
        assert proactive_started.wait(2) and task_started.wait(2)
        clocks = (101, 106)
        assert withdrawn.wait(2)
        assert any(not job.done() and job not in desktop.proactive_jobs for job in desktop.jobs)


def test_daily_memory_requires_explicit_sharing_and_only_includes_active_global_personal_entries(tmp_path):
    from personal_ai.persistence.database import Store
    from personal_ai.personalization.memory import Memory, MemoryValue

    state, inbox = tmp_path / 'state', tmp_path / 'inbox'
    state.mkdir()
    inbox.mkdir()
    memory = Memory(Store(state / 'tickets.sqlite3'))
    personal = memory.remember(MemoryValue(key='interest', text='喜欢机器人调度', scope='global', kind='user'))
    memory.remember(MemoryValue(key='stack', text='私有项目实现', scope='global', kind='project'))
    memory.remember(MemoryValue(key='project', text='其他项目偏好', scope='another-project', kind='user'))
    expired = memory.remember(MemoryValue(key='old', text='已过期偏好', scope='global', kind='user'))
    candidate = memory.remember(MemoryValue(key='pending', text='候选偏好', scope='global', kind='user'))
    with memory.store.session() as db:
        db.execute('UPDATE memories SET expires_at=1 WHERE id=?', (expired,))
        db.execute("UPDATE memories SET status='candidate' WHERE id=?", (candidate,))
    prompts = []
    async def runner(prompt):
        prompts.append(prompt)
        return '可以继续聊。'
    def app():
        return create_app(state, inbox, 'token', runner=runner, context_budget=ContextBudget(20000, 1000), interval=60)
    with TestClient(app()) as client:
        assert client.get('/daily-chat', headers=AUTH).json()['memory_sharing']['enabled'] is False
        client.post('/daily-chat', headers=AUTH, json={'prompt': '聊聊兴趣'}).raise_for_status()
        assert '喜欢机器人调度' not in prompts[-1]
        assert client.put('/daily-chat/memories/sharing', headers=AUTH, json={'enabled': 'yes'}).status_code == 422
        client.put('/daily-chat/memories/sharing', headers=AUTH, json={'enabled': True}).raise_for_status()
        client.post('/daily-chat', headers=AUTH, json={'prompt': '聊聊兴趣'}).raise_for_status()
        assert '喜欢机器人调度' in prompts[-1]
        for excluded in ('私有项目实现', '其他项目偏好', '已过期偏好', '候选偏好'):
            assert excluded not in prompts[-1]
    with TestClient(app()) as client:
        assert client.get('/daily-chat', headers=AUTH).json()['memory_sharing']['enabled'] is True
        client.put('/daily-chat/memories/sharing', headers=AUTH, json={'enabled': False}).raise_for_status()
        client.post('/daily-chat', headers=AUTH, json={'prompt': '接着聊'}).raise_for_status()
        assert '喜欢机器人调度' not in prompts[-1]


@pytest.mark.parametrize('settings', [{'paused': True}, {'enabled': False}, {'min_hours': 3}])
def test_proactive_settings_do_not_discard_an_inflight_user_reply(tmp_path, settings):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    state, inbox = tmp_path / 'state', tmp_path / 'inbox'
    state.mkdir()
    inbox.mkdir()
    started = Event()
    release = asyncio.Event()

    async def runner(prompt):
        started.set()
        await release.wait()
        return '正常回复。'

    with TestClient(create_app(state, inbox, 'token', runner=runner,
                              context_budget=ContextBudget(20000, 1000), interval=60), headers=AUTH) as client:
        client.put('/proactive-chat', json={'enabled': True}).raise_for_status()
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(client.post, '/daily-chat', json={'prompt': '继续聊天'})
            try:
                assert started.wait(3)
                client.put('/proactive-chat', json=settings).raise_for_status()
            finally:
                client.portal.call(release.set)
            reply = pending.result(timeout=3).raise_for_status().json()
        assert [row['source'] for row in reply['messages']] == ['user', 'reply']
        assert reply['messages'][-1]['content'] == '正常回复。'
        status = client.get('/proactive-chat').raise_for_status().json()
        assert status['generated_count'] == status['sent_count'] == 0
        assert status['usage']['attempted_dispatches'] == 1


@pytest.mark.parametrize('followup', [False, True])
def test_runtime_request_preserves_inflight_daily_reply(tmp_path, followup):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from personal_ai.application.runtime_service import RuntimeService
    from personal_ai.domain.calls import ModelTurn
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.runtime import RuntimeStore

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    started = Event()
    release = asyncio.Event()

    async def runner(prompt):
        started.set()
        await release.wait()
        return '继续日常聊天。'

    class TaskAdapter:
        async def send(self, messages, tools):
            return ModelTurn(text='工作回复。')

    endpoint = '/runtime/tasks'
    if followup:
        number, session = runtime.create_submission('工作', '原任务', system_messages=lambda _: ())
        runtime.complete_reply(number, session, '上一轮完成。', turn_detail={})
        endpoint += f'/{number}/followup'
    app = create_app(tmp_path, inbox, 'token', runner=runner, context_budget=ContextBudget(20000, 1000),
                     runtime_service=RuntimeService(runtime, TaskAdapter))
    with TestClient(app, headers=AUTH) as client, ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(client.post, '/daily-chat', json={'prompt': '聊聊架构'})
        try:
            assert started.wait(3)
            assert client.post(endpoint, json={'prompt': '工作请求'}).status_code == 202
        finally:
            client.portal.call(release.set)
        reply = pending.result(timeout=3).raise_for_status().json()
        assert [row['source'] for row in reply['messages']] == ['user', 'reply']
        assert reply['messages'][-1]['content'] == '继续日常聊天。'
        status = client.get('/proactive-chat').raise_for_status().json()
        assert status['generated_count'] == 0
        assert status['usage']['attempted_dispatches'] == 1


def test_revoke_then_reenable_during_reply_does_not_accept_old_model_response(tmp_path):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    state, inbox = tmp_path / 'state', tmp_path / 'inbox'
    state.mkdir()
    inbox.mkdir()
    started = Event()
    release = None
    async def runner(prompt):
        nonlocal release
        release = asyncio.Event()
        started.set()
        await release.wait()
        return '撤权前生成的旧响应'
    with TestClient(create_app(state, inbox, 'token', runner=runner,
                              context_budget=ContextBudget(20000, 1000), interval=60)) as client:
        client.put('/daily-chat/memories/sharing', headers=AUTH, json={'enabled': True}).raise_for_status()
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(client.post, '/daily-chat', headers=AUTH, json={'prompt': '继续'})
            try:
                assert started.wait(3)
                for enabled in (False, True):
                    client.put('/daily-chat/memories/sharing', headers=AUTH, json={'enabled': enabled}).raise_for_status()
            finally:
                if release is not None:
                    client.portal.call(release.set)
            assert pending.result(timeout=3).status_code == 409
        history = client.get('/daily-chat', headers=AUTH).raise_for_status().json()
        assert [row['role'] for row in history['messages']] == ['user']
        assert history['status']['generation_status'] == 'idle'


def test_memory_grant_changes_with_endpoint_fingerprint_and_history_and_revoke_work_without_key(tmp_path, monkeypatch):
    from personal_ai.adapters.pi.profiles import ModelCatalog
    from personal_ai.adapters.pi.runner import PiRunner

    state, inbox = tmp_path / 'state', tmp_path / 'inbox'
    state.mkdir()
    inbox.mkdir()
    catalog = ModelCatalog.model_validate({'default': 'fixture', 'models': {'fixture': {
        'endpoint': 'fixture', 'base_url': 'https://original.example/v1', 'protocol': 'openai-completions',
        'credential_env': 'DAILY_FIXTURE_API_KEY', 'model': 'same-model',
        'context_window': 16000, 'max_output_tokens': 512,
    }}})
    monkeypatch.setenv('DAILY_FIXTURE_API_KEY', 'fixture')
    runner = PiRunner(state, 'fixture', 'same-model', None)
    with TestClient(create_app(state, inbox, 'token', runner=runner, model_catalog=catalog, interval=60)) as client:
        grant = client.put('/daily-chat/memories/sharing', headers=AUTH, json={'enabled': True}).raise_for_status().json()
        assert client.get('/daily-chat', headers=AUTH).json()['memory_sharing']['enabled']
        catalog.models['fixture'] = catalog.models['fixture'].model_copy(update={'base_url': 'https://changed.example/v1'})
        changed = client.get('/daily-chat', headers=AUTH).raise_for_status().json()['memory_sharing']
        assert changed['model'] == grant['model']
        assert changed['memory_identity'] != grant['memory_identity']
        assert not changed['enabled']
        client.put('/daily-chat/memories/sharing', headers=AUTH, json={'enabled': True}).raise_for_status()
        monkeypatch.delenv('DAILY_FIXTURE_API_KEY')
        assert client.get('/daily-chat', headers=AUTH).status_code == 200
        assert client.put('/daily-chat/memories/sharing', headers=AUTH, json={'enabled': False}).status_code == 200
        assert client.put('/daily-chat/memories/sharing', headers=AUTH, json={'enabled': True}).status_code == 409
        assert client.get('/daily-chat', headers=AUTH).json()['memory_sharing']['enabled'] is False


@pytest.mark.parametrize('timing', ['before_dispatch', 'after_response'])
def test_daily_chat_rechecks_native_model_config_before_dispatch_and_before_save(tmp_path, monkeypatch, timing):
    import json
    from types import SimpleNamespace

    from personal_ai.adapters.pi.runner import PiRunner

    state, inbox = tmp_path / 'state', tmp_path / 'inbox'
    state.mkdir()
    inbox.mkdir()
    runner = PiRunner(state, 'fixture', 'same-model', None)
    runner.agent_dir.mkdir(parents=True, exist_ok=True)
    model_file = runner.agent_dir / 'models.json'
    def config(url):
        model_file.write_text(json.dumps({'providers': {'fixture': {'api': 'openai-completions', 'baseUrl': url,
            'apiKey': '$FIXTURE_API_KEY', 'models': [{'id': 'same-model', 'contextWindow': 16000, 'maxTokens': 512}]}}}))
    config('https://original.example/v1')
    async def budget(self):
        return ContextBudget(16000, 512)
    async def run(self, prompt, on_dispatch=None, **kwargs):
        if timing == 'before_dispatch':
            config('https://changed.example/v1')
        on_dispatch()
        if timing == 'after_response':
            config('https://changed.example/v1')
        return SimpleNamespace(text='旧配置响应', tokens=3, tokens_partial=False, token_usage=None)
    monkeypatch.setattr(PiRunner, 'budget', budget)
    monkeypatch.setattr(PiRunner, 'run', run)
    with TestClient(create_app(state, inbox, 'token', runner=runner, interval=60)) as client:
        result = client.post('/daily-chat', headers=AUTH, json={'prompt': '继续'})
        assert result.status_code == 409
        history = client.get('/daily-chat', headers=AUTH).raise_for_status().json()
        assert [m['role'] for m in history['messages']] == ['user']
        assert history['status']['generation_status'] == 'idle'
        assert history['status']['usage']['attempted_dispatches'] == int(timing == 'after_response')


@pytest.mark.parametrize(('configured', 'detail'), [
    (False, '尚未配置聊天模型'),
    (True, '上下文额度不足'),
])
def test_daily_chat_preflight_failure_reports_saved_message(tmp_path, configured, detail):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    prompt = '日常聊天消息' * 1000

    async def runner(prompt):
        pytest.fail('上下文检查失败时不得调用模型')

    app = create_app(tmp_path, inbox, 'token', runner=runner if configured else None,
                     context_budget=ContextBudget(4096, 512), interval=60)
    with TestClient(app, headers=AUTH) as client:
        response = client.post('/daily-chat', json={'prompt': prompt})
        assert response.status_code == 409
        assert '消息已保存' in response.json()['detail']
        assert detail in response.json()['detail']
        history = client.get('/daily-chat').raise_for_status().json()
        assert [(row['role'], row['content']) for row in history['messages']] == [('user', prompt)]
        assert history['status']['usage']['attempted_dispatches'] == 0
        assert history['status']['generation_status'] == 'idle'


@pytest.mark.parametrize(('reason', 'status', 'detail'), [
    ('provider_authentication', 502, '鉴权失败（HTTP 401）'),
    ('timeout', 504, '超过本地模型调用时限'),
    ('provider_timeout', 504, '等待模型服务超时'),
    ('provider_http_429', 503, '限流（HTTP 429）'),
    ('provider_quota_exhausted', 502, '供应商额度已耗尽'),
    ('provider_overloaded', 503, '供应商在响应流中报告过载'),
    ('provider_http_503', 503, '暂不可用（HTTP 503）'),
    ('provider_connection', 502, '连接失败或响应流中断'),
    ('output_limit', 502, '达到模型输出上限'),
    ('failed', 502, '模型调用失败'),
])
def test_daily_chat_provider_failure_preserves_message_and_reason(tmp_path, reason, status, detail):
    from personal_ai.adapters.pi.runner import WorkerError

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        if len(calls) == 1:
            raise WorkerError('private provider error body', reason=reason, tokens=12)
        return '继续聊天。'

    app = create_app(tmp_path, inbox, 'token', runner=runner, context_budget=ContextBudget(20000, 1000), interval=60)
    with TestClient(app, raise_server_exceptions=False) as client:
        result = client.post('/daily-chat', headers=AUTH, json={'prompt': '讨论个人助手'})
        assert result.status_code == status
        assert detail in result.json()['detail']
        assert '消息已保存' in result.json()['detail']
        assert 'private provider' not in result.text
        history = client.get('/daily-chat', headers=AUTH).raise_for_status().json()
        assert [m['content'] for m in history['messages']] == ['讨论个人助手']
        generation, = history['status']['generations']
        assert generation['status'] == 'failed' and generation['error'] == reason
        assert history['status']['usage']['attempted_dispatches'] == 1
        assert history['status']['generation_status'] == 'idle'
        assert history['status']['generated_count'] == 0
        response = client.post('/daily-chat', headers=AUTH, json={'prompt': '继续'}).raise_for_status().json()
        assert [m['role'] for m in response['messages']] == ['user', 'user', 'assistant']
        assert len(calls) == 2 and '讨论个人助手' in calls[1]


def test_failed_desktop_notification_keeps_original_proactive_message_available(tmp_path, monkeypatch, caplog):
    from datetime import datetime, timedelta, timezone
    from time import monotonic, sleep

    from personal_ai.adapters.desktop import DesktopNotifications
    from personal_ai.persistence.database import Store

    state, inbox = tmp_path / 'state', tmp_path / 'inbox'
    state.mkdir()
    inbox.mkdir()
    store = Store(state / 'tickets.sqlite3')
    store.set_auto(inbox, True, daily_limit=5)
    calls, notices = [], []
    monkeypatch.setenv('DBUS_SESSION_BUS_ADDRESS', 'test')

    class FailedNotification:
        returncode = 1

        async def wait(self):
            return self.returncode

    async def spawn(_python, _worker, title, number, _executable, _state, _port, command, **_kwargs):
        notices.append((title, int(number), command))
        return FailedNotification()

    async def runner(prompt):
        calls.append(prompt)
        return '今天要不要聊聊模块划分？'

    monkeypatch.setattr('personal_ai.adapters.desktop.asyncio.create_subprocess_exec', spawn)
    app = create_app(state, inbox, 'token', runner=runner, interval=0.05,
                     context_budget=ContextBudget(20000, 1000), desktop_notifications=DesktopNotifications(state, 8765))
    with TestClient(app, headers=AUTH) as client:
        client.put('/proactive-chat', json={'enabled': True}).raise_for_status()
        before = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
        with store.session() as db:
            db.execute('UPDATE proactive_chat_state SET last_user_at=?,next_due_at=? WHERE id=1', (before, before))
        deadline = monotonic() + 3
        while '的桌面通知发送失败' not in caplog.text:
            assert monotonic() < deadline
            sleep(0.02)
        history = proactive_history(client)
        message, = history['messages']
        assert message['source'] == 'proactive' and message['content'] == '今天要不要聊聊模块划分？'
        assert client.get(f'/daily-chat/{message["id"]}').status_code == 404
        assert notices == [('主动聊天有一条未读消息', history['session']['id'], 'proactive-chat-open')]
        status = history['status']
        assert status['sent_count'] == status['generated_count'] == status['usage']['attempted_dispatches'] == 1
    with TestClient(create_app(state, inbox, 'token', runner=runner), headers=AUTH) as client:
        history = proactive_history(client)
        assert history['messages'] == [message]
        assert history['status']['usage']['attempted_dispatches'] == 1
    assert len(calls) == len(notices) == 1


def test_memory_settings_preserve_unanswered_pause_until_user_sends_message(tmp_path):
    from datetime import datetime, timedelta, timezone

    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords

    state, inbox = tmp_path / 'state', tmp_path / 'inbox'
    state.mkdir()
    inbox.mkdir()
    now = datetime(2026, 11, 30, 8, tzinfo=timezone.utc)
    records = ProactiveChatRecords(Store(state / 'tickets.sqlite3'), clock=lambda: now,
                                  interval=lambda low, high: low)
    records.configure(enabled=True)
    for text in ('最近有什么想聊的？', '上次的话题还想接着聊吗？'):
        now += timedelta(hours=2)
        records.complete(records.reserve(), text)

    async def runner(prompt):
        return '我们继续聊。'

    app = create_app(state, inbox, 'token', runner=runner, interval=60,
                     context_budget=ContextBudget(20000, 1000))
    with TestClient(app, headers=AUTH) as client:
        before = client.get('/proactive-chat').raise_for_status().json()
        assert before['pause_reason'] == 'unanswered'
        for enabled in (True, False):
            client.put('/daily-chat/memories/sharing', json={'enabled': enabled}).raise_for_status()
            current = client.get('/proactive-chat').raise_for_status().json()
            assert current['pause_reason'] == 'unanswered'
            assert current['unanswered_count'] == 2
            assert current['last_user_at'] == before['last_user_at']
        client.post('/daily-chat', json={'prompt': '继续聊吧'}).raise_for_status()
        assert client.get('/proactive-chat').json()['pause_reason'] == 'unanswered'
        session_id = client.get('/proactive-chat/session').json()['id']
        client.post(f'/proactive-chat/session/{session_id}', json={'prompt': '继续这个话题'}).raise_for_status()
        current = client.get('/proactive-chat').raise_for_status().json()
        assert current['pause_reason'] == 'none'
        assert current['unanswered_count'] == 0


def test_proactive_scheduler_waits_for_current_overwrite_decision(tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    from time import monotonic, sleep

    from personal_ai.application.runtime_service import RuntimeService
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords
    from personal_ai.persistence.repositories.runtime import RuntimeStore
    from personal_ai.runtime.contracts import ToolCall

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task_id = runtime.create_task('覆盖示例文件', mode='background')
    session_id = runtime.create_session(task_id)
    reason = 'overwrite_requires_explicit_authorization'
    record = runtime.record_tool_call(
        task_id, session_id, ToolCall('write-call', 'write', {'path': 'sample.md', 'content': '拟稿'}),
        status='denied', side_effect='none', reason=reason,
        edit_preview={'path': 'sample.md', 'diff': '覆盖预览'},
    )
    runtime.finish(task_id, session_id, 'blocked', reason=reason)
    instant = datetime.now().astimezone().replace(hour=9, minute=0, second=0, microsecond=0)

    def records(store):
        return ProactiveChatRecords(store, clock=lambda: instant)

    monkeypatch.setattr('personal_ai.interfaces.http.api.ProactiveChatRecords', records)

    async def runner(prompt):
        assert '主动发起一条简短' in prompt
        return '今天想聊聊什么？'

    service = RuntimeService(runtime, None)
    with TestClient(create_app(tmp_path, inbox, 'token', runner=runner, runtime_service=service,
                              context_budget=ContextBudget(20000, 1000), interval=0.05), headers=AUTH) as client:
        client.put('/model-budget', json={'daily_model_limit': 2}).raise_for_status()
        enabled = client.put('/proactive-chat', json={'enabled': True, 'min_hours': 2,
                                                      'max_hours': 2}).raise_for_status().json()

        def wait_until(predicate):
            deadline = monotonic() + 2
            while True:
                status = client.get('/proactive-chat').raise_for_status().json()
                if predicate(status):
                    return status
                assert monotonic() < deadline, status
                sleep(0.02)

        instant += timedelta(hours=2, seconds=1)
        deferred = wait_until(lambda status: status['next_due_at'] != enabled['next_due_at'])
        assert deferred['generated_count'] == deferred['sent_count'] == deferred['usage']['attempted_dispatches'] == 0
        client.post(f'/runtime/tasks/{task_id}/reject-write/{record}').raise_for_status()
        assert client.get('/attention').raise_for_status().json() == []
        after_rejection = client.get('/proactive-chat').raise_for_status().json()
        assert after_rejection['next_due_at'] == deferred['next_due_at'] and after_rejection['generated_count'] == 0

        instant += timedelta(hours=2, seconds=1)
        sent = wait_until(lambda status: status['next_due_at'] != deferred['next_due_at'])
        assert sent['generated_count'] == sent['sent_count'] == sent['usage']['attempted_dispatches'] == 1

        attempt = runtime.create_attempt(task_id, reason='manual_retry')
        retry_session = runtime.create_session(task_id, attempt=attempt['number'])
        runtime.finish(task_id, retry_session, 'blocked', reason='permission_not_authorized')
        instant += timedelta(hours=2, seconds=1)
        retry_deferred = wait_until(lambda status: status['next_due_at'] != sent['next_due_at'])
        assert retry_deferred['generated_count'] == retry_deferred['sent_count'] == 1
        assert retry_deferred['usage']['attempted_dispatches'] == 1


def test_workspace_chat_footer_shows_latest_reply_usage(tmp_path, monkeypatch):
    from personal_ai.adapters.pi.profiles import ModelCatalog
    from personal_ai.adapters.pi.runner import PiRunner, WorkerResult
    from personal_ai.domain.usage import TokenUsage
    from personal_ai.interfaces.cli import chat

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    catalog = ModelCatalog.model_validate({'default': 'fixture', 'models': {'fixture': {
        'endpoint': 'fixture', 'base_url': 'https://fixture.example/v1', 'protocol': 'openai-completions',
        'credential_env': 'DAILY_FIXTURE_API_KEY', 'model': 'fixture-model',
        'context_window': 16000, 'max_output_tokens': 512,
    }}})
    monkeypatch.setenv('DAILY_FIXTURE_API_KEY', 'fixture')
    monkeypatch.setenv('TERM', 'xterm')
    results = iter([
        WorkerResult(text='你好', tokens=42, tokens_partial=True, token_usage=TokenUsage(input=30, output=12)),
        WorkerResult(text='很高兴见到你'),
    ])

    async def budget(self):
        return ContextBudget(16000, 512)

    async def run(self, prompt, on_dispatch, *, images=()):
        assert not images
        on_dispatch()
        return next(results)

    monkeypatch.setattr(PiRunner, 'budget', budget)
    monkeypatch.setattr(PiRunner, 'run', run)
    prompts = iter(['你好', '介绍一下你自己', '/exit'])
    statuses = []
    footers = []

    from contextlib import nullcontext
    from time import sleep

    class RecordingComposer(chat.Composer):
        available = True
        active = staticmethod(nullcontext)

        def render(self, label):
            pass

        def key(self, timeout):
            sleep(timeout)

        def read_prompt(self, label, draft, candidates):
            statuses.append(self.status)
            footers.append(self.session_status)
            return next(prompts)

        def message(self, speaker, content, *, markdown):
            pass

    monkeypatch.setattr(chat, 'Composer', RecordingComposer)
    runner = PiRunner(tmp_path, 'fixture', 'fixture-model', None)
    app = create_app(tmp_path, inbox, 'token', runner=runner, model_catalog=catalog, interval=60)
    with TestClient(app, headers=AUTH) as client:
        def call_api(path, *, method='GET', body=None, timeout=None):
            if path == '/integrations/wechat':
                return {'bound': True}
            return client.request(method, path, json=body).raise_for_status().json()

        chat.runtime_chat(call_api, workspace_chat=True)

    assert footers[0].startswith('fixture-model 思考未知 · ')
    assert footers[0].endswith(' · 新会话')
    assert footers[1].endswith(' · 你好')
    assert footers[2] == footers[1]
    assert statuses == ['', 'Token 42（部分）', 'Token 未知']


def test_delete_daily_chat_starts_fresh_after_restart(tmp_path):
    state, inbox = tmp_path / 'state', tmp_path / 'inbox'
    state.mkdir()
    inbox.mkdir()
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        return '日常回复'

    def app():
        return create_app(state, inbox, 'token', runner=runner, context_budget=ContextBudget(20000, 1000), interval=60)

    with TestClient(app()) as client:
        sent = client.post('/daily-chat', headers=AUTH, json={'prompt': '旧聊天内容'}).raise_for_status().json()
        message_id = sent['message_id']
        assert client.delete('/daily-chat').status_code == 401
        assert client.delete('/daily-chat', headers=AUTH).raise_for_status().json() == {'deleted': True}
        assert client.get(f'/daily-chat/{message_id}', headers=AUTH).status_code == 404
        assert client.get('/daily-chat', headers=AUTH).json()['messages'] == []
        assert len(calls) == 1
    with TestClient(app()) as client:
        sent = client.post('/daily-chat', headers=AUTH, json={'prompt': '新聊天内容'}).raise_for_status().json()
        assert sent['message_id'] > message_id
        assert [row['content'] for row in sent['messages']] == ['新聊天内容', '日常回复']
        assert '旧聊天内容' not in calls[-1]


def test_daily_sessions_isolate_context_and_restore_archives_after_restart(tmp_path):
    state, inbox = tmp_path / 'state', tmp_path / 'inbox'
    state.mkdir()
    inbox.mkdir()
    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        return '测试回复'

    def app():
        return create_app(state, inbox, 'token', runner=runner, context_budget=ContextBudget(20000, 1000), interval=60)

    with TestClient(app()) as client:
        client.post('/daily-chat', headers=AUTH, json={'prompt': '第一段专用内容'}).raise_for_status()
        client.put('/daily-chat/session', headers=AUTH, json={'action': 'archive'}).raise_for_status()
        client.put('/daily-chat/session', headers=AUTH, json={'action': 'new'}).raise_for_status()
        client.post('/daily-chat', headers=AUTH, json={'prompt': '第二段专用内容'}).raise_for_status()
        assert '第一段专用内容' not in prompts[-1]

    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords

    records = ProactiveChatRecords(Store(state / 'tickets.sqlite3'))
    first, = records.sessions(archived=True)
    second, = records.sessions()
    assert first['id'] != second['id']
    with TestClient(app()) as client:
        client.put('/daily-chat/session', headers=AUTH,
                   json={'action': 'open', 'session_id': first['id']}).raise_for_status()
        client.post('/daily-chat', headers=AUTH, json={'prompt': '继续第一段'}).raise_for_status()
        assert '第一段专用内容' in prompts[-1] and '第二段专用内容' not in prompts[-1]
        client.delete('/daily-chat', headers=AUTH).raise_for_status()
        assert client.get('/daily-chat', headers=AUTH, params={'session_id': first['id']}).json()['messages'] == []
    assert [row['id'] for row in records.sessions()] == [second['id']]
    with records.store.session() as db:
        assert db.execute('SELECT count(*) FROM daily_chat_messages WHERE session_id=?', (first['id'],)).fetchone()[0] == 0


def test_daily_session_migration_keeps_only_visible_history(tmp_path):
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords

    store = Store(tmp_path / 'legacy.sqlite3')
    with store.session() as db:
        db.executescript('''CREATE TABLE daily_chat_messages (
            id INTEGER PRIMARY KEY, role TEXT NOT NULL, source TEXT NOT NULL,
            content TEXT NOT NULL, created_at TEXT NOT NULL);
            INSERT INTO daily_chat_messages VALUES (1,'user','user','旧版已隐藏','2026-12-07T08:00:00+00:00');
            INSERT INTO daily_chat_messages VALUES (2,'user','user','旧版仍可见','2026-12-08T08:00:00+00:00');
            CREATE TABLE proactive_chat_state (
            id INTEGER PRIMARY KEY, paused INTEGER NOT NULL DEFAULT 0,
            unanswered_count INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
            hidden_through_message_id INTEGER NOT NULL DEFAULT 0);
            INSERT INTO proactive_chat_state VALUES (1,0,0,'2026-12-08T08:00:00+00:00',1);
        ''')
    records = ProactiveChatRecords(store)
    active, = records.sessions()
    assert [message['content'] for message in records.messages()] == ['旧版仍可见']
    records.delete_conversation()
    assert records.sessions() == [] and records.message(1) is None
    with store.session() as db:
        assert db.execute('SELECT id,session_id FROM daily_chat_messages').fetchall()[0][:] == (1, None)
    assert ProactiveChatRecords(store).sessions() == []


def test_daily_session_model_survives_restart_and_follows_replacement_api_order(tmp_path, monkeypatch):
    from personal_ai.adapters.pi.profiles import ModelCatalog
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords

    state, inbox = tmp_path / 'state', tmp_path / 'inbox'
    state.mkdir()
    inbox.mkdir()
    monkeypatch.setenv('FIXTURE_DAILY_SESSION_KEY', 'fixture')
    calls = []

    async def generate(records, selected, **kwargs):
        calls.append(selected.model)
        generation = records.reserve(source='reply')
        return records.complete(generation, '日常回复')

    monkeypatch.setattr('personal_ai.interfaces.http.api.generate_proactive_chat', generate)
    model_ids = ['z-returned-first', 'a-returned-second']
    queries = []

    def fetch(url, protocol, key):
        queries.append(url)
        return dict.fromkeys(model_ids, {})

    monkeypatch.setattr('personal_ai.interfaces.http.api.fetch_models', fetch)

    def app(port):
        profile = {'endpoint': 'relay', 'base_url': f'http://127.0.0.1:{port}/v1',
                   'protocol': 'openai-completions', 'credential_env': 'FIXTURE_DAILY_SESSION_KEY',
                   'context_window': 32000, 'max_output_tokens': 8192}
        catalog = ModelCatalog.model_validate({'default': 'first', 'models': {
            'first': profile | {'model': 'first-id'}, 'second': profile | {'model': 'second-id'}}})
        return create_app(state, inbox, 'token', runner=catalog.runner(state, catalog.default, workspace=state),
                          model_catalog=catalog, interval=60)

    with TestClient(app(1), headers=AUTH) as client:
        client.put('/daily-chat/model', json={'alias': 'second'}).raise_for_status()
        client.post('/daily-chat', json={'prompt': '第一段会话'}).raise_for_status()
        client.put('/daily-chat/session', json={'action': 'new'}).raise_for_status()
        client.post('/daily-chat', json={'prompt': '第二段会话'}).raise_for_status()
    assert calls == ['second-id', 'first-id']

    records = ProactiveChatRecords(Store(state / 'tickets.sqlite3'))
    second, first = records.sessions()

    def reopen(client, session):
        return client.put('/daily-chat/session', json={'action': 'open', 'session_id': session['id']})

    with TestClient(app(1), headers=AUTH) as client:
        assert reopen(client, first).raise_for_status().json()['model_selection']['alias'] == 'second'
        assert reopen(client, second).raise_for_status().json()['model_selection']['alias'] == 'first'
    assert queries == []
    with TestClient(app(2), headers=AUTH) as client:
        model_ids.clear()
        assert reopen(client, first).status_code == 409
        assert client.get('/daily-chat').json()['session_title'] == '第二段会话'
        assert records.session_model(first['id'])['model'] == 'second-id'
        model_ids.extend(['z-returned-first', 'a-returned-second'])
        restored = reopen(client, first).raise_for_status().json()
        assert restored['api_changed'] is True
        assert restored['model_selection']['model'] == 'z-returned-first'
        assert client.post('/daily-chat', json={'prompt': '继续第一段'}).raise_for_status().json()['model_alias'] == restored['model_selection']['alias']
        assert reopen(client, first).raise_for_status().json()['api_changed'] is False
    assert calls == ['second-id', 'first-id', 'z-returned-first']
    assert queries == ['http://127.0.0.1:2/v1'] * 2


def test_proactive_session_unread_context_disable_and_delete(tmp_path):
    from datetime import datetime, timedelta, timezone
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords

    state, inbox = tmp_path / 'state', tmp_path / 'inbox'
    state.mkdir()
    inbox.mkdir()
    start = datetime(2026, 12, 10, 8, tzinfo=timezone.utc)
    now = [start]
    records = ProactiveChatRecords(Store(state / 'tickets.sqlite3'), clock=lambda: now[0],
                                   interval=lambda low, high: low)
    records.user_activity(content='只允许留在总会话的测试标记')
    records.configure(enabled=True)
    session_id = records.proactive_session()['id']
    for content in ('主动聊天第一条', '主动聊天第二条'):
        now[0] += timedelta(hours=2)
        last_message = records.complete(records.reserve(), content)
    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        return '可以聊工作感受。要执行工作，请回总会话。'

    path = f'/proactive-chat/session/{session_id}'
    with TestClient(create_app(state, inbox, 'token', runner=runner, interval=60,
                              context_budget=ContextBudget(20000, 1000)), headers=AUTH) as client:
        assert client.get('/proactive-chat/session').json() == {'id': session_id, 'unread': True}
        assert client.get(f'/daily-chat?session_id={session_id}').status_code == 404
        client.get(path).raise_for_status()
        client.post('/daily-chat', json={'prompt': '总会话继续发言'}).raise_for_status()
        assert client.get('/proactive-chat/session').json()['unread']
        client.put(f'{path}/read/{last_message}').raise_for_status()
        assert not client.get('/proactive-chat/session').json()['unread']
        assert client.get('/proactive-chat').json()['pause_reason'] == 'unanswered'
        client.put('/proactive-chat', json={'enabled': False}).raise_for_status()
        client.post(path, json={'prompt': '帮我修改这个文件', 'workspace_routing': True}).raise_for_status()
        assert client.get('/proactive-chat').json()['pause_reason'] == 'none'
        assert '主动聊天第一条' in prompts[-1]
        assert '只允许留在总会话的测试标记' not in prompts[-1]
        assert 'route_work' not in prompts[-1]
        assert '回总会话重新发送' in prompts[-1]
        client.put('/proactive-chat', json={'enabled': True}).raise_for_status()
        assert client.get('/proactive-chat/session').json() == {'id': session_id, 'unread': False}
        client.delete(path).raise_for_status()
        assert client.get('/proactive-chat').json()['enabled'] == 0
        assert client.get(path).status_code == 404
        assert client.get('/daily-chat').json()['messages'][0]['content'] == '只允许留在总会话的测试标记'
        client.put('/proactive-chat', json={'enabled': True}).raise_for_status()
        entry = client.get('/proactive-chat/session').json()
        assert entry['id'] != session_id and not entry['unread']
        assert client.get(f"/proactive-chat/session/{entry['id']}").json()['messages'] == []


@pytest.mark.parametrize('outcome',['cancel','error','success'])
def test_background_scheduler_wakes_after_reply(tmp_path,monkeypatch,outcome):
    import asyncio
    from threading import Event
    from personal_ai.adapters.pi.runner import WorkerError
    from personal_ai.persistence.database import Store
    wake_seen = Event()
    started = Event()
    original = Store.claim_review_format_repair
    def claim(self):
        if started.is_set():
            wake_seen.set()
        return original(self)
    monkeypatch.setattr(Store,'claim_review_format_repair',claim)
    async def runner(prompt):
        started.set()
        if outcome=='cancel':
            raise asyncio.CancelledError()
        if outcome=='error':
            raise WorkerError('test',reason='timeout')
        return '收到'
    inbox=tmp_path/'inbox'
    inbox.mkdir()
    app=create_app(tmp_path,inbox,'token',runner=runner,context_budget=ContextBudget(20000,1000),interval=60)
    with TestClient(app,headers=AUTH,raise_server_exceptions=False) as client:
        result=client.post('/daily-chat',json={'prompt':'请回复收到'})
        assert started.is_set()
        assert result.status_code=={'success':200,'error':504,'cancel':500}[outcome]
        assert wake_seen.wait(3)
