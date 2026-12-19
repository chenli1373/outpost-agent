"""Foundation 1.5 core regression: generic object reference boundaries.

This suite intentionally uses only product runtime objects. It must not depend on
personal/业务 skills or reports.
"""

import json

import pytest

from personal_ai.persistence.database import Store
from personal_ai.runtime import RuntimeStore


def _runtime(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('整理通用项目材料')
    session = runtime.create_session(task)
    with runtime.store.session() as db:
        message = db.execute(
            "INSERT INTO runtime_messages(session_id,role,content,created_at) VALUES (?,?,?,datetime('now')) RETURNING id",
            (session, 'user', '设计说明.md'),
        ).fetchone()[0]
        db.execute(
            'INSERT INTO runtime_input_materials(input_id,names) VALUES (?,?)',
            (message, json.dumps(['设计说明.md'], ensure_ascii=False)),
        )
    artifact = runtime.record_artifact(
        task, session, kind='runtime_file', format='pdf',
        content_ref='file:///tmp/foundation15.pdf', version=1,
    )
    runtime.record_delivery(
        task, artifact['id'], channel='local', target='本人',
        idempotency_key='foundation15-regression', status='sent',
    )
    return runtime, task, session, message, artifact


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('任务 #999 的最新结果在哪里', 'not_found'),
        ('会话 #999 的状态', 'not_found'),
        ('产物 #999 在哪里', 'not_found'),
        ('交付记录 #999 是否已发送', 'not_found'),
        ('材料 #999 在哪里', 'not_found'),
    ],
)
def test_explicit_missing_anchors_never_fall_back_to_current_context(tmp_path, text, expected):
    runtime, task, session, _, _ = _runtime(tmp_path)
    result = runtime.resolve_references(text, current_task_id=task, session_id=session)
    assert result['status'] == expected
    assert result['resolved'] is None
    assert result['candidates'] == []


def test_explicit_child_anchor_and_parent_scope_are_resolved_precisely(tmp_path):
    runtime, task, session, message, artifact = _runtime(tmp_path)
    assert runtime.resolve_references(f'会话 #{session}')['resolved']['id'] == session
    assert runtime.resolve_references(f'材料 #{message}')['resolved']['id'] == message
    assert runtime.resolve_references(f'产物 #{artifact["id"]}')['resolved']['id'] == artifact['id']

    with runtime.store.session() as db:
        delivery = db.execute(
            'SELECT id FROM runtime_delivery_attempts WHERE artifact_id=?', (artifact['id'],)
        ).fetchone()['id']
    assert runtime.resolve_references(f'交付记录 #{delivery}')['resolved']['id'] == delivery


def test_explicit_parent_and_filename_do_not_return_another_child(tmp_path):
    runtime, task, _, _, _ = _runtime(tmp_path)
    result = runtime.resolve_references(f'任务 #{task} 里的不存在的文件.xlsx')
    assert result['status'] == 'not_found'
    assert result['resolved'] is None


def test_unanchored_follow_up_still_uses_context_only_when_unique(tmp_path):
    runtime, task, _, _, artifact = _runtime(tmp_path)
    result = runtime.resolve_references('最新结果在哪里', current_task_id=task)
    assert result['status'] == 'resolved'
    assert result['resolved']['id'] == artifact['id']
