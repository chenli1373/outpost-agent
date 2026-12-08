import sqlite3

import pytest

from personal_ai.artifacts import export_runtime_artifact
from personal_ai.domain.calls import ToolCall
from personal_ai.domain.session import Message
from personal_ai.persistence.database import Store
from personal_ai.persistence.repositories.runtime import RuntimeStore


def test_runtime_artifact_reference_is_persisted_without_content_duplication(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task_id = runtime.create_task('保存回复')
    session_id = runtime.create_session(task_id)
    artifact = runtime.record_artifact(task_id, session_id, kind='draft', format='text/markdown',
                                       content_ref='runtime-message://4')
    assert artifact['version'] == 1
    assert artifact['content_ref'] == 'runtime-message://4'
    assert runtime.artifacts(task_id) == [artifact]


def test_complete_reply_rolls_back_artifact_and_message_on_state_write_failure(tmp_path):
    database = Store(tmp_path / 'state.sqlite3')
    runtime = RuntimeStore(database)
    task_id = runtime.create_task('完成回复')
    session_id = runtime.create_session(task_id)
    with database.session() as db:
        db.execute('''CREATE TRIGGER fail_completion BEFORE UPDATE OF status ON runtime_tasks
                      WHEN NEW.status='completed'
                      BEGIN SELECT RAISE(ABORT, 'completion write failed'); END''')

    with pytest.raises(sqlite3.IntegrityError, match='completion write failed'):
        runtime.complete_reply(task_id, session_id, '回复', turn_detail={'turn': 1})

    assert runtime.task(task_id)['status'] == 'running'
    assert runtime.session(session_id)['status'] == 'running'
    assert not runtime.messages(session_id)
    assert not runtime.artifacts(task_id)
    assert [event['type'] for event in runtime.events(task_id)] == ['task_created', 'session_started']


def test_runtime_artifact_read_is_scoped_to_its_own_assistant_message(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task_id = runtime.create_task('保存回复')
    session_id = runtime.create_session(task_id)
    other_task = runtime.create_task('另一项任务')
    other_session = runtime.create_session(other_task)
    source = runtime.append_message(session_id, Message('user', '不导出输入'))
    reply = runtime.append_message(session_id, Message('assistant', '可导出正文'))
    for owner, session, message, readable in (
        (task_id, session_id, reply, True),
        (task_id, session_id, source, False),
        (other_task, other_session, reply, False),
    ):
        artifact = runtime.record_artifact(owner, session, kind='runtime_response', format='text/plain',
                                           content_ref=f'runtime-message://{message}')
        if readable:
            assert runtime.read_artifact(owner, artifact['id']) == artifact | {'content': '可导出正文'}
            with pytest.raises(KeyError):
                runtime.read_artifact(other_task, artifact['id'])
        else:
            with pytest.raises(KeyError):
                runtime.read_artifact(owner, artifact['id'])


def test_runtime_export_uses_recorded_format_and_never_overwrites(tmp_path):
    artifact = {'id': 2, 'task_id': 1, 'format': 'text/markdown', 'content': '# 摘要\n'}
    output = export_runtime_artifact(artifact, tmp_path)
    assert output.name == 'runtime-1-artifact-2.md'
    assert output.read_text(encoding='utf-8') == '# 摘要\n'
    assert output.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        export_runtime_artifact(artifact | {'content': '不能覆盖'}, tmp_path)
    with pytest.raises(ValueError, match='不支持导出格式'):
        export_runtime_artifact(artifact | {'format': 'application/pdf'}, tmp_path)
    assert output.read_text(encoding='utf-8') == '# 摘要\n'
    assert list(tmp_path.iterdir()) == [output]


@pytest.mark.parametrize('native', [False, True])
def test_edit_snapshot_dispatch_is_atomic_and_artifact_is_task_scoped(tmp_path, native):
    database = Store(tmp_path / 'state.sqlite3')
    runtime = RuntimeStore(database)
    task_id = runtime.create_task('编辑内容', tool_call_limit=1)
    session_id = runtime.create_session(task_id)
    other_task = runtime.create_task('另一项任务')
    call = ToolCall('edit-1', 'edit', {})
    call_id = None if native else runtime.record_tool_call(task_id, session_id, call)
    with database.session() as db:
        db.execute('''CREATE TRIGGER fail_snapshot BEFORE INSERT ON runtime_edit_snapshots
                      BEGIN SELECT RAISE(ABORT, 'snapshot write failed'); END''')

    kwargs = {'side_effect': 'filesystem', 'edit_preview': {'diff': '-原文\n+更新\n'},
              'edit_snapshot': '\ufeff原文\r\n保留'.encode()}

    def dispatch():
        if native:
            return runtime.record_tool_call(task_id, session_id, call, status='dispatched', **kwargs)
        return runtime.dispatch_tool_call(call_id, **kwargs)

    with pytest.raises(sqlite3.IntegrityError, match='snapshot write failed'):
        dispatch()
    assert [row['status'] for row in runtime.tool_calls(task_id)] == ([] if native else ['proposed'])
    assert runtime.task(task_id)['tool_calls'] == 0
    assert runtime.edit_previews(task_id) == runtime.artifacts(task_id) == []

    with database.session() as db:
        db.execute('DROP TRIGGER fail_snapshot')
    assert dispatch()
    assert runtime.task(task_id)['tool_calls'] == 1
    preview, = runtime.edit_previews(task_id)
    artifact_id = preview['snapshot_artifact_id']
    artifact = runtime.read_artifact(task_id, artifact_id)
    with pytest.raises(KeyError):
        runtime.read_artifact(other_task, artifact_id)
    output = export_runtime_artifact(artifact, tmp_path)
    with pytest.raises(FileExistsError):
        export_runtime_artifact(artifact, tmp_path)
    assert output.read_bytes() == kwargs['edit_snapshot']


def test_model_skill_versions_follow_attempts_and_freeze_at_each_reply(tmp_path):
    import json

    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('记录实际加载版本')
    session = runtime.create_session(task)

    def loaded(name, *, status='ok', page=0, field='skill'):
        identity = {'version': name, 'digest': f'包-{name}', 'rules_digest': f'规则-{name}'}
        runtime.append_message(session, Message('tool', json.dumps({
            'status': status, field: identity | {'offset': page},
        }), 'skill', f'{name}-{page}'))
        return identity

    first = loaded('v1')
    loaded('v1', page=40, field='data')
    loaded('denied', status='failed', field='data')
    runtime.append_message(session, Message('tool', '{"status":"ok","data":"无版本信息"}', 'skill', 'no-identity'))
    original = runtime.complete_reply(task, session, '首次结果', turn_detail={})
    second = loaded('v2', field='data')
    assert runtime.loaded_skill_versions(session, second['digest']) == {'v2'}
    latest = runtime.complete_reply(task, session, '后续结果', turn_detail={})
    branch, _, _ = runtime.fork_interactive(task, original['id'], model_call_limit=None, tool_call_limit=None,
                                         tool_proposal_limit=None, context_chars_limit=None)
    runtime.create_attempt(task)
    assert runtime.task(task)['loaded_skills'] == [first, second]
    assert [row['loaded_skills'] for row in runtime.attempts(task)] == [[first, second], []]
    assert runtime.read_artifact(task, original['id'])['loaded_skills'] == [first]
    assert runtime.read_artifact(task, latest['id'])['loaded_skills'] == [first, second]
    assert runtime.task(branch)['loaded_skills'] == runtime.artifacts(branch)[0]['loaded_skills'] == [first]
    assert runtime.artifacts(task)[1]['skill_version'] is None

    with runtime.store.session() as db:
        db.execute('ALTER TABLE runtime_artifacts DROP COLUMN loaded_skills')
    migrated = RuntimeStore(runtime.store)
    assert migrated.read_artifact(task, original['id'])['loaded_skills'] == [first]
    assert migrated.read_artifact(task, latest['id'])['loaded_skills'] == [first, second]
