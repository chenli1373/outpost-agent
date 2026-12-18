from hashlib import sha256
import sqlite3

import pytest
from fastapi.testclient import TestClient

from personal_ai.application.project_memory import ProjectMemory
from personal_ai.application.task_learning import TaskLearning
from personal_ai.interfaces.cli.chat import runtime_chat
from personal_ai.interfaces.http.api import create_app
from personal_ai.persistence.database import StateConflict, Store
from personal_ai.personalization.memory import Memory
from personal_ai.runtime import RuntimeService, RuntimeStore


def completed(runtime, *, project='甲', inbox='weekly', skill='weekly'):
    task, session = runtime.create_submission('周报', '第一稿', system_messages=lambda _: (),
        project_key=project, skill_scope=skill, observation_scope=inbox, skill_version='weekly-v1')
    artifact = runtime.complete_reply(task, session, '原稿内容', turn_detail={})
    return task, session, artifact['id']


@pytest.fixture
def runtime(tmp_path):
    return RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))


def test_notes_are_local_idempotent_and_deleted_with_session(runtime):
    task, session, first = completed(runtime)
    other, _, wrong = completed(runtime, project='乙')
    original = runtime.messages(session)
    learning = TaskLearning(runtime)
    receipt = learning.comment(task, first, '本稿删掉最后一段')
    assert learning.comment(task, first, '本稿删掉最后一段') == receipt
    assert receipt['attempt_id'] == runtime.attempts(task)[0]['id']
    assert runtime.messages(session) == original
    assert not runtime.accepted_artifact_ids(task)
    assert not Memory(runtime.store).list()
    assert '本稿删掉' not in str(runtime.events(task))
    with pytest.raises(KeyError):
        learning.comment(task, wrong, '错误的成果')
    assert not learning.notes(other, wrong)['notes']
    runtime.append_followup(task, '第二稿', max_turns=5)
    second = runtime.complete_reply(task, session, '新稿内容', turn_detail={})['id']
    learning = TaskLearning(RuntimeStore(Store(runtime.store.path)))
    assert not learning.notes(task, second)['notes']
    note, = learning.notes(task, first)['notes']
    assert note['text'] == '本稿删掉最后一段'
    runtime.delete_interactive(task, session)
    with runtime.store.session() as db:
        assert not db.execute('SELECT * FROM runtime_artifact_notes').fetchall()


def test_preferences_are_bound_to_source_project_model_and_future_context(runtime):
    task, session, first = completed(runtime)
    memory = Memory(runtime.store)
    learning = TaskLearning(runtime)
    project = runtime.task(task)['project_digest']
    receipt = learning.prefer(memory, task, first, 'summary', '摘要用列表')
    context = ProjectMemory(memory)
    assert runtime.task(task)['preference_ids'] == '[]'
    assert not context.context('weekly', project, 'test', '周报')
    runtime.store.set_auto('weekly', True)
    assert not context.context('weekly', project, 'test', '周报')
    memory.set_sharing('weekly', 'test', True)
    row, = context.context('weekly', project, 'test', '周报')
    assert row['id'] == receipt['memory_id'] and row['value'] == '摘要用列表'
    for source, digest, model in [('weekly', sha256('乙'.encode()).hexdigest(), 'test'),
                                  ('research', project, 'test'), ('weekly', project, 'other')]:
        assert not context.context(source, digest, model, '周报')
    assert not memory.active_for('global')
    with pytest.raises(StateConflict):
        learning.prefer(memory, task, first, 'summary', '覆盖旧偏好')
    assert len(memory.list()) == 1
    event, = [e for e in runtime.events(task) if e['type'] == 'project_preference_confirmed']
    assert event['detail'] == receipt
    assert '摘要用列表' not in str(event)
    memory.set_sharing('weekly', 'test', False)
    assert not context.context('weekly', project, 'test')
    runtime.delete_interactive(task, session)
    assert len(memory.list()) == 1


def test_preference_and_source_receipt_rollback_together(runtime, monkeypatch):
    task, _, first = completed(runtime)
    memory = Memory(runtime.store)

    def fail(*args):
        raise sqlite3.OperationalError('模拟写入失败')

    monkeypatch.setattr(runtime, 'link_preference', fail)
    with pytest.raises(sqlite3.OperationalError):
        TaskLearning(runtime).prefer(memory, task, first, 'summary', '摘要用列表')
    assert not memory.list()


def test_weekly_revision_freezes_selected_version_only(runtime):
    task, session, first = completed(runtime)
    runtime.append_followup(task, '第二稿', max_turns=5)
    second = runtime.complete_reply(task, session, '新稿内容', turn_detail={})['id']
    learning = TaskLearning(runtime)
    learning.comment(task, first, '仅留本地')
    _, origin = learning.weekly_source(task, first, 'weekly', '甲')
    assert origin['artifact_id'] == first and first != second
    assert origin['artifact_version'] == runtime.artifacts(task)[0]['version']
    assert origin['content'] == '原稿内容' and '仅留本地' not in str(origin)
    assert origin['content_sha256'] == sha256('原稿内容'.encode()).hexdigest()
    for inbox, project in [('weekly', '乙'), ('elsewhere', '甲')]:
        with pytest.raises(StateConflict):
            learning.weekly_source(task, first, inbox, project)


def test_feedback_http_requires_explicit_confirmation_and_never_falls_back_to_global(runtime, tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    task, _, first = completed(runtime, inbox=str(inbox), skill='research')
    plain, _, other = completed(runtime, project=None)
    service = RuntimeService(runtime, lambda: pytest.fail('不调用模型'))
    headers = {'Authorization': 'Bearer test-token'}
    route = f'/runtime/tasks/{task}/artifacts/{first}'
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        assert client.get(route + '/feedback').status_code == 401
        assert client.post(route + '/feedback', json={'text': '仅本次'}).status_code == 401
        client.post(route + '/feedback', headers=headers, json={'text': '仅本次'}).raise_for_status()
        assert client.get(route + '/feedback', headers=headers).json()['notes'][0]['text'] == '仅本次'
        history = client.get('/runtime/deliveries', headers=headers).raise_for_status().json()
        assert '仅本次' not in str(history)
        assert {i['artifact_id']: i['note_count'] for i in history['items']} == {first: 1, other: 0}
        pref = {'key': 'summary', 'text': '简洁', 'confirmed': True}
        for change, code in [({'confirmed': False}, 409), ({'confirmed': 1}, 422),
                             ({'scope': 'global'}, 422), ({'text': '密码=示例'}, 409)]:
            assert client.post(route + '/preference', headers=headers, json=pref | change).status_code == code
        assert client.post(f'/runtime/tasks/{plain}/artifacts/{other}/preference',
                           headers=headers, json=pref).status_code == 409
        assert not Memory(runtime.store).list()
        client.post(route + '/preference', headers=headers, json=pref).raise_for_status()
        assert not Memory(runtime.store).sharing(inbox, 'test')
        Memory(runtime.store).set_sharing(inbox, 'test', True)
        details = client.get(f'/memories?task_id={plain}', headers=headers).raise_for_status().json()
        assert not details['sharing'] and not details['diagnostics']['sharing']


def test_cli_does_not_forward_local_notes_to_learn(monkeypatch, capsys):
    commands = iter(['/feedback 8 这次删一段', '/feedback 8', '/prefer 8 tone 简短', 'n',
                     '/prefer 8 tone 简短', 'y', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(commands))
    posted = []

    def api(path, *, method='GET', body=None):
        if method == 'POST':
            posted.append((path, body))
            return {'artifact_version': 1, 'memory_id': 3}
        if path.endswith('/feedback'):
            return {'notes': [{'id': 1, 'text': '这次删一段'}]}
        return {'id': 7, 'status': 'completed', 'mode': 'interactive', 'result': '稿件'}

    runtime_chat(api, 7)
    assert posted == [('/runtime/tasks/7/artifacts/8/feedback', {'text': '这次删一段'}),
                      ('/runtime/tasks/7/artifacts/8/preference', {'key': 'tone', 'text': '简短', 'confirmed': True})]
    assert '这次删一段' in capsys.readouterr().out


def test_incremental_learning_requires_independent_accepted_sources(runtime):
    from personal_ai.personalization.learning import pending
    learning = TaskLearning(runtime)
    memory = Memory(runtime.store)
    for project in ['甲', '乙', '甲']:
        task, session, artifact = completed(runtime, project=project)
        for _ in range(2):
            learning.comment(task, artifact, '标题格式用短句')
            learning.comment(task, artifact, '这次标题格式用长句')
        assert not pending(memory)
        runtime.accept_artifact(task, artifact)
    item, = pending(memory)
    assert item['tasks'] == [1, 3] and item['text'] == '标题格式用短句'
    assert pending(memory) == [item]
    scope = Memory.project_scope('weekly', runtime.task(task)['project_digest'])
    assert not memory.active_for(scope)
    memory.confirm(item['id'])
    assert memory.active_for(scope)[0]['value'] == item['text']
    assert not memory.active_for('global') and not pending(memory)
    runtime.delete_interactive(task, session)
    assert not memory.active_for(scope)
    new_task, _, new_artifact = completed(runtime)
    learning.comment(new_task, new_artifact, "标题格式用短句")
    runtime.accept_artifact(new_task, new_artifact)
    assert not memory.active_for(scope)


def test_choice_counterexample_blocks_stale_confirmation(runtime):
    from personal_ai.personalization.learning import pending
    memory = Memory(runtime.store)
    choices = ['简要说明', '详细推导']
    for choice in [0, 0, 1]:
        task, _, artifact = completed(runtime)
        runtime.accept_artifact(task, artifact)
        TaskLearning(runtime).comment(task, artifact, choices[choice], choices)
        if task == 2:
            item, = pending(memory)
    assert not pending(memory)
    with pytest.raises(StateConflict):
        memory.confirm(item['id'])


def test_declining_learning_cools_suggestions(runtime):
    from personal_ai.personalization.learning import pending
    memory = Memory(runtime.store)
    for i in range(3):
        task, _, artifact = completed(runtime)
        runtime.accept_artifact(task, artifact)
        TaskLearning(runtime).comment(task, artifact, '以后先写结论')
        if i == 1:
            item, = pending(memory)
            memory.dismiss_suggestion(item['id'])
    assert not pending(memory)


def test_repeated_feedback_requires_distinct_visible_tasks_in_one_project(runtime):
    from personal_ai.personalization.learning import repeated_feedback
    from personal_ai.interfaces.cli.memory import manage_personal_memory
    for project in ['甲', '乙', '甲']:
        task, session, artifact = completed(runtime, project=project)
        result = TaskLearning(runtime).comment(task, artifact, '每次都漏掉说明')
        assert result['improvement']['route'] == 'check_evidence'
        if task < 3:
            assert not repeated_feedback(runtime.store)
    item, = repeated_feedback(runtime.store)
    messages = []
    assert manage_personal_memory('最近有哪些做法值得改进？', lambda _: {'improvements': [item]}, None, messages.append)
    assert '#1' in messages[0] and '#3' in messages[0] and '#2' not in messages[0]
    with runtime.store.session() as db:
        db.execute("""INSERT INTO repair_runs(kind,scope,status,max_rounds,trigger)
            VALUES ('runtime_harness','runtime:3','needs_review',3,json_object('task_id',?))""", (task,))
    assert not repeated_feedback(runtime.store)
    with runtime.store.session() as db:
        db.execute("DELETE FROM repair_runs WHERE scope='runtime:3'")
    assert repeated_feedback(runtime.store)
    runtime.delete_interactive(task, session)
    assert not repeated_feedback(runtime.store)


def test_project_preference_matches_recipient(runtime):
    task, _, artifact = completed(runtime)
    memory = Memory(runtime.store)
    TaskLearning(runtime).prefer(memory, task, artifact, 'tone', '给小周写信时语气要正式')
    runtime.store.set_auto('weekly', True)
    memory.set_sharing('weekly', 'test', True)
    args = ('weekly', runtime.task(task)['project_digest'], 'test')
    context = ProjectMemory(memory).context
    assert context(*args, '给小周写信') and not context(*args, '给小王写信')
    assert context(*args, None)
