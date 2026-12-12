import asyncio
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

from personal_ai.interfaces.cli.chat import runtime_chat
from personal_ai.interfaces.http.api import create_app
from personal_ai.persistence.database import StateConflict, Store
from personal_ai.runtime import ModelTurn, RuntimeService, RuntimeStore


class Echo:
    async def send(self, messages, tools):
        return ModelTurn(text=messages[-1].content)


def make_service(root):
    return RuntimeService(RuntimeStore(Store(root / 'tickets.sqlite3')), Echo)


def test_reopen_fifo_and_atomic_input_receipts(tmp_path):
    async def run():
        service = make_service(tmp_path)
        handle = await service.submit('第一条')
        task = handle.task_id
        inputs = service.runtime.inputs
        receipt = inputs.enqueue(task, 'one', '第二条')
        inputs.enqueue(task, 'two', '第三条')
        assert inputs.enqueue(task, 'one', '第二条') == receipt
        with pytest.raises(StateConflict):
            inputs.enqueue(task, 'one', '另一条')
        await service.wait(task)
        await service.shutdown()
        service = make_service(tmp_path)
        inputs = service.runtime.inputs
        with pytest.raises(StateConflict, match='排队'):
            await service.followup(task, '插队')
        with pytest.raises(StateConflict, match='队列'):
            await service.followup(task, '第三条', record_input=lambda db, t, s, m: inputs.accept(db, t, s, 'local', 'two'))
        for remaining in (1, 0):
            await service.dispatch_inputs(lambda _: None)
            await service.wait(task)
            assert len(inputs.pending(task)) == remaining
        assert inputs.enqueue(task, 'one', '第二条')['status'] == 'accepted'
        assert [m.content for m in service.runtime.messages(handle.session_id) if m.role == 'user'] == [
            '第一条', '第二条', '第三条']
        await service.shutdown()

    asyncio.run(run())


def test_external_turn_blocks_only_its_own_session(tmp_path):
    async def run():
        service = make_service(tmp_path)
        inputs = service.runtime.inputs
        first = (await service.submit('甲')).task_id
        second = (await service.submit('乙')).task_id
        await service.wait(first)
        await service.wait(second)
        with service.runtime.store.session() as db:
            inputs.reserve_external(db, first, 'remote')
        inputs.enqueue(first, 'local1', '等前一条')
        inputs.enqueue(second, 'local2', '独立处理')
        seen = []
        await service.dispatch_inputs(seen.append)
        await service.wait(second)
        assert seen == [second]
        assert len(inputs.pending(first)) == 2
        with service.runtime.store.session() as db:
            inputs.release_external(db, 'remote')
        await service.dispatch_inputs(seen.append)
        await service.wait(first)
        assert seen == [second, first]
        await service.shutdown()

    asyncio.run(run())


def test_budget_exhaustion_retains_unsent_draft(tmp_path):
    async def run():
        service = make_service(tmp_path)
        task = (await service.submit('唯一一次', model_call_limit=1)).task_id
        inputs = service.runtime.inputs
        item = inputs.enqueue(task, 'local', '不应执行')
        await service.wait(task)
        await service.dispatch_inputs(lambda _: None)
        assert inputs.pending(task)[0]['status'] == 'draft'
        assert inputs.withdraw(task, item['id']) == '不应执行'
        assert not inputs.pending(task)
        await service.shutdown()

    asyncio.run(run())


def test_http_queue_scheduler_and_authentication(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    service = make_service(tmp_path)
    runtime = service.runtime
    task, session = runtime.create_submission('任务', '首轮', system_messages=lambda _: [])
    runtime.complete_reply(task, session, '完成', turn_detail={})
    app = create_app(tmp_path, inbox, 'test-token', runtime_service=service, interval=0.05)
    path = f'/runtime/tasks/{task}/queue'
    body = {'id': 'a' * 32, 'prompt': '下一轮'}
    with TestClient(app) as client:
        assert client.post(path, json=body).status_code in (401, 403)
        client.headers['Authorization'] = 'Bearer test-token'
        first = client.post(path, json=body).raise_for_status().json()
        until = monotonic() + 5
        while client.get(path).raise_for_status().json() or runtime.task(task)['status'] != 'completed':
            assert monotonic() < until
            sleep(0.02)
        assert client.post(path, json=body).json() == first | {'status': 'accepted'}
        assert client.delete(f"{path}/{first['id']}").status_code == 409
        assert [m.content for m in runtime.messages(session) if m.role == 'user'] == ['首轮', '下一轮']


def test_shared_tab_queues_on_service_only_once(monkeypatch, capsys):
    keys = iter([('text', '稍后处理'), 'tab', None])
    writes = []
    task = {'id': 7, 'mode': 'interactive', 'status': 'running', 'shared_inputs': True}
    now = iter(range(20))

    def call(path, *, method='GET', body=None):
        if method == 'POST':
            writes.append((path, body['prompt']))
            return {'id': 23, 'status': 'queued'}
        if writes:
            return task | {'status': 'completed', 'result': '完成', 'progress': []}
        return task

    monkeypatch.setattr('personal_ai.interfaces.cli.chat.monotonic', lambda: next(now))
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.key', lambda *_: next(keys))
    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', lambda *_: '/exit')
    runtime_chat(call, 7)
    assert writes == [('/runtime/tasks/7/queue', '稍后处理')]
    assert '消息 #23' in capsys.readouterr().out


def test_withdrawn_input_cannot_be_replayed_or_switch_model(tmp_path):
    runtime = make_service(tmp_path).runtime
    task, session = runtime.create_submission('项目', '任务', system_messages=lambda _: [])
    runtime.complete_reply(task, session, '完成', turn_detail={})
    inputs = runtime.inputs
    item = inputs.enqueue(task, 'local', '不再需要')
    with pytest.raises(StateConflict, match='切换模型'):
        runtime.select_model(task, None, {'alias': 'other'})
    assert inputs.withdraw(task, item['id']) == '不再需要'
    assert inputs.enqueue(task, 'local', '不再需要')['status'] == 'withdrawn'
    assert not inputs.has_pending(task)


def test_cli_inspect_and_withdraw_does_not_submit_again(monkeypatch, capsys):
    prompts = iter(['/queue add 稍后处理', '/queue', '/queue undo 9', '/exit'])
    writes = []
    drafts = []

    def read(self, label, draft, candidates):
        drafts.append(draft)
        return next(prompts)

    def call(path, *, method='GET', body=None):
        if method == 'POST':
            writes.append(body['prompt'])
            return {'id': 9, 'status': 'queued'}
        if method == 'DELETE':
            assert path == '/runtime/tasks/7/queue/9'
            return {'prompt': '稍后处理'}
        if path.endswith('/queue'):
            return [{'id': 9, 'prompt': '稍后处理', 'status': 'queued'}]
        return {'id': 7, 'mode': 'interactive', 'status': 'completed', 'result': '完成'}

    monkeypatch.setattr('personal_ai.interfaces.cli.terminal.Composer.read', read)
    runtime_chat(call, 7)
    assert writes == ['稍后处理']
    assert '#9 排队中' in capsys.readouterr().out
    assert drafts[-1] == '稍后处理'
