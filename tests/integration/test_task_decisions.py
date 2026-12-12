import asyncio

import pytest
from fastapi.testclient import TestClient

from personal_ai.application.task_decisions import TaskDecisions
from personal_ai.interfaces.cli.chat import runtime_chat
from personal_ai.interfaces.http.api import create_app
from personal_ai.persistence.database import StateConflict, Store
from personal_ai.runtime import RuntimeService, RuntimeStore

AUTH = {'Authorization': 'Bearer test-token'}


def submission(runtime):
    return runtime.create_submission('私有目标', '输入', mode='interactive', system_messages=lambda _: ())


def test_delivery_history_pins_acceptance_and_hides_contents(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task, session = submission(runtime)
    first = runtime.complete_reply(task, session, '私有原稿', turn_detail={})['id']
    service = RuntimeService(runtime, lambda: None)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        for route in ('/runtime/todo', '/runtime/deliveries'):
            assert client.get(route).status_code == 401
        assert client.get('/runtime/deliveries?before=0', headers=AUTH).status_code == 422
        for _ in range(2):
            client.post(f'/runtime/tasks/{task}/artifacts/{first}/accept', headers=AUTH).raise_for_status()
        runtime.append_followup(task, '修改', max_turns=4)
        second = runtime.complete_reply(task, session, '私有新版', turn_detail={})['id']
        runtime.record_project_archive(task, second, '/私有目录')
        page = client.get('/runtime/deliveries', headers=AUTH).raise_for_status().json()
        assert '私有' not in str(page)
        assert [(i['artifact_id'], i['state'], i['accepted']) for i in page['items']] == [
            (second, 'saved', False), (first, 'generated', True)]
        old = client.get(f'/runtime/deliveries?before={second}', headers=AUTH).json()
        assert old['items'] == page['items'][1:]
        runtime.event(task, None, 'project_archive_failed', {'error': '私有目录'})
        todo = client.get('/runtime/todo', headers=AUTH).json()
        assert todo == client.get('/attention', headers=AUTH).json()
        assert len(todo) == 1 and todo[0]['state'] == 'failed' and '私有' not in str(todo)
        runtime.event(task, None, 'project_archive_retried', {})
        assert client.get('/runtime/todo', headers=AUTH).json() == []


def test_conflicts_survive_restart_and_clear_together(tmp_path):
    path = tmp_path / 'runtime.sqlite3'
    runtime = RuntimeStore(Store(path))
    task, session = submission(runtime)
    numbers = []
    for index in range(2):
        if index:
            runtime.append_followup(task, '修改', max_turns=4)
        number = runtime.complete_reply(task, session, '稿件', turn_detail={})['id']
        numbers.append(number)
        for _ in range(2):
            runtime.event(task, None, 'project_archive_failed',
                          {'artifact_id': number, 'conflict': True, 'reason': '私有路径'})
    runtime = RuntimeStore(Store(path))
    decisions = TaskDecisions(RuntimeService(runtime, lambda: None))
    before = runtime.events(task)
    assert [item['artifact_id'] for item in decisions.pending()] == numbers
    assert '私有' not in str(decisions.pending())
    assert {item['state'] for item in decisions.history()['items']} == {'conflict'}
    assert runtime.events(task) == before
    runtime.record_delivery_resolution(task, numbers, 'keep', output=None, selected=number,
                                       published='私有路径', base_artifact=None, base=None)
    assert decisions.pending() == runtime.project_archive_failures(task) == []
    assert {item['state'] for item in decisions.history()['items']} == {'keep'}
    runtime.archive_interactive(task, session, True)
    assert decisions.history()['items'] == []


def test_expired_or_rejected_web_request_cannot_be_approved(tmp_path):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
        task, _ = submission(runtime)
        service = RuntimeService(runtime, lambda: None)
        decisions = TaskDecisions(service)
        waiting = asyncio.create_task(service._request_web_approval(task, ['https://example.invalid']))
        await asyncio.sleep(0)
        number = service.status(task)['pending_web_approval']['id']
        item, = decisions.pending()
        assert item['request_id'] == number and 'example.invalid' not in str(item)
        with pytest.raises(StateConflict):
            await decisions.decide_web(task, 'expired', True)
        await decisions.decide_web(task, number, False)
        assert not await waiting
        assert decisions.pending() == []
        with pytest.raises(StateConflict):
            await decisions.decide_web(task, number, True)

    asyncio.run(run())


def test_desk_commands_are_read_only(monkeypatch, capsys):
    inputs = iter(['/todo', '/deliveries', '/deliveries 9', '/deliveries -1', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    calls = []

    def api(path):
        calls.append(path)
        if path == '/runtime/todo':
            return [{'task_id': 3, 'missing': '文件冲突待处理', 'artifact_id': 9}]
        return {'items': [{'artifact_id': 9, 'task_id': 3, 'version': 2, 'state': 'saved',
                           'reviewed': True, 'accepted': True}], 'next_before': 9}

    runtime_chat(api)
    assert calls == ['/runtime/todo', '/runtime/deliveries', '/runtime/deliveries?before=9']
    output = capsys.readouterr().out
    assert '文件冲突待处理 · 成果 #9 · /tasks 3' in output
    assert '成果 #9 v2 · 已保存 · 已审查 · 已接受' in output


def test_delivery_cursor_does_not_skip_versions_after_new_insert(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    decisions = TaskDecisions(RuntimeService(runtime, lambda: None))

    def generate():
        task, session = submission(runtime)
        return runtime.complete_reply(task, session, '稿件', turn_detail={})['id']

    numbers = [generate() for _ in range(21)]
    first = decisions.history()
    assert len(first['items']) == 20
    generate()
    rest = decisions.history(before=first['next_before'])
    assert rest['next_before'] is None
    assert [item['artifact_id'] for item in first['items'] + rest['items']] == numbers[::-1]
