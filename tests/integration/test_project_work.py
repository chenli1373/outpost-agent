import sqlite3

import pytest
from fastapi.testclient import TestClient

from personal_ai.application.project_work import ProjectWork
from personal_ai.interfaces.http.api import create_app
from personal_ai.persistence.database import StateConflict, Store
from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords
from personal_ai.runtime import RuntimeService, RuntimeStore


@pytest.fixture
def project(tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task, _ = runtime.create_submission('进度', '查看进度', system_messages=lambda _: [],
                                       project_directory=str(root), project_progress=True)
    return ProjectWork(runtime, root), task, root


def test_project_entry_points_share_candidates_without_granting_trust(project):
    work, task, root = project
    assert work.sessions('论文', alias_only=True) is None
    assert work.register('论文', str(root)) == str(root)
    rows = work.sessions('论文', alias_only=True)
    assert rows == work.sessions('当前目录') == work.sessions(str(root), progress_only=True)
    assert [row['task_id'] for row in rows['sessions']] == [task]
    assert work.binding('论文', mode='interactive', project_key=None) == str(root)
    assert not work.runtime.project_trust(str(root))
    with pytest.raises(StateConflict, match='不一致'):
        work.binding('论文', mode='interactive', project_key='其他')
    root.rename(root.parent / 'original')
    root.symlink_to(root.parent / 'original')
    for alias_only in (False, True):
        with pytest.raises(StateConflict, match='重新登记'):
            work.sessions('论文', alias_only=alias_only)


def test_schedule_validates_before_writing_and_survives_reopen(project, monkeypatch):
    work, task, root = project
    monkeypatch.setattr('personal_ai.application.project_work.time', lambda: 1000)

    def reject(task_id):
        raise StateConflict('模型不可用')

    with pytest.raises(StateConflict, match='模型不可用'):
        work.set_schedule(task, interval_seconds=60, repetitions=2, validate_model=reject)
    assert work.schedule(task) is None
    seen = []
    plan = work.set_schedule(task, interval_seconds=60, repetitions=2, validate_model=seen.append)
    assert seen == [task]
    assert plan['due_at'] == 1060 and plan['remaining'] == 2
    reopened = ProjectWork(RuntimeStore(Store(work.runtime.store.path)), root)
    assert reopened.schedule(task) == plan
    reopened.cancel_schedule(task)
    assert work.schedule(task) is None


def test_project_handoff_http_contract(project, tmp_path):
    work, task, root = project
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    service = RuntimeService(work.runtime, lambda: pytest.fail('交办回执不调用模型'))
    app = create_app(tmp_path, inbox, 'test-token', runtime_service=service, launch_directory=root)
    with TestClient(app, headers={'Authorization': 'Bearer test-token'}) as client:
        chat = ProactiveChatRecords(work.runtime.store)
        reply = chat.complete(chat.reserve(source='reply'), '转交项目', work_route=True)
        alias = client.put('/runtime/project-alias', json={'name': '论文', 'path': str(root)})
        assert alias.raise_for_status().json() == {'name': '论文', 'directory': str(root)}
        assert client.get('/runtime/project-short-name', params={'name': '论文'}).json() == work.sessions('论文')
        url = f'/runtime/tasks/{task}/detach?work_route_reply_id={reply}'
        for saved in (True, False):
            assert client.post(url).raise_for_status().json() == {'task_id': task, 'receipt_saved': saved}
        assert chat.message(reply)['content'] == f'已交办后台任务 #{task} · {root}。用 /tasks {task} 查看最新状态。'
        assert sum(event['type'] == 'chat_detached' for event in work.runtime.events(task)) == 1


def test_handoff_rolls_back_on_receipt_write_error(project, monkeypatch):
    work, task, _ = project
    chat = ProactiveChatRecords(work.runtime.store)
    reply = chat.complete(chat.reserve(source='reply'), '转交项目', work_route=True)
    write = chat.record_work_receipt

    def fail_after_write(*args, **kwargs):
        assert write(*args, **kwargs)
        raise sqlite3.OperationalError('写入失败')

    monkeypatch.setattr(chat, 'record_work_receipt', fail_after_write)
    with pytest.raises(sqlite3.OperationalError):
        work.detach(task, chat, reply_id=reply)
    assert not work.runtime.is_chat_detached(task)
    assert chat.message(reply)['source'] == 'work_route'
