"""脚本权限持久化与入口约束；不代表脚本业务验收。"""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from personal_ai.interfaces.http.api import create_app
from personal_ai.persistence.database import Store
from personal_ai.policy import PermissionBroker
from personal_ai.runtime import RuntimeService, RuntimeStore


def deadline(minutes=10):
    return datetime.now(timezone.utc) + timedelta(minutes=minutes)


def test_legacy_bash_authorization_does_not_enable_scripts(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('旧任务')
    broker = PermissionBroker()
    assert broker.authorize({'shell.command'}, expires_at=deadline())
    runtime.set_permission(task, broker)
    with runtime.store.session() as db:
        db.execute('ALTER TABLE runtime_permissions DROP COLUMN skill_scripts')
    reopened = RuntimeStore(Store(runtime.store.path))
    assert reopened.permission_broker(task).skill_scripts is False
    assert reopened.permission(task)['skill_scripts'] is False


def test_explicit_script_grant_persists_and_renewal_cannot_expand_scope(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('脚本任务', skill_scope='installed', skill_version='fixed-version')
    broker = PermissionBroker()
    assert broker.authorize({'shell.command'}, expires_at=deadline())
    assert not broker.authorize({'shell.command'}, expires_at=deadline(20), renew=True, skill_scripts=True)
    assert broker.authorize({'shell.command'}, expires_at=deadline(), skill_scripts=True)
    runtime.set_permission(task, broker)
    restored = RuntimeStore(Store(runtime.store.path)).permission_broker(task)
    assert restored.skill_scripts is True
    assert restored.authorize({'shell.command'}, expires_at=deadline(20), renew=True)
    assert restored.skill_scripts is True
    assert not restored.authorize({'shell.command'}, expires_at=deadline(25), renew=True, skill_scripts=False)
    assert restored.authorize({'document.read'}, expires_at=deadline())
    assert restored.skill_scripts is False


@pytest.mark.parametrize('value', ['true', 1, {}])
def test_script_grant_requires_boolean(value):
    with pytest.raises(ValueError, match='布尔'):
        PermissionBroker().authorize({'shell.command'}, expires_at=deadline(), skill_scripts=value)


def test_script_grant_requires_bash_capability():
    with pytest.raises(ValueError, match='shell.command'):
        PermissionBroker().authorize({'document.read'}, expires_at=deadline(), skill_scripts=True)


@pytest.mark.parametrize('installed', [True, False])
def test_service_initial_script_grant_requires_fixed_installed_skill(tmp_path, installed):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('脚本任务', skill_scope='installed' if installed else None,
                               skill_version='fixed-version' if installed else None)
    session = runtime.create_session(task)
    runtime.finish(task, session, 'blocked')
    service = RuntimeService(runtime, lambda: pytest.fail('授权不启动模型'), permission_factory=PermissionBroker)
    operation = service.authorize(task, {'shell.command'}, expires_at=deadline(), initial=True, skill_scripts=True)
    if installed:
        assert asyncio.run(operation)
        assert runtime.permission_broker(task).skill_scripts is True
        assert runtime.events(task)[-1]['detail']['skill_scripts'] is True
    else:
        with pytest.raises(ValueError, match='固定的已安装'):
            asyncio.run(operation)
        assert runtime.permission_broker(task).skill_scripts is False


def test_http_script_grant_is_strict_and_visible_in_task_status(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('脚本任务', skill_scope='installed', skill_version='fixed-version')
    session = runtime.create_session(task)
    runtime.finish(task, session, 'blocked')
    service = RuntimeService(runtime, lambda: pytest.fail('授权不启动模型'), permission_factory=PermissionBroker)
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        body = {'initial': True, 'capabilities': ['shell.command'], 'expires_at': deadline().isoformat()}
        path = f'/runtime/tasks/{task}/authorize'
        headers = {'Authorization': 'Bearer test-token'}
        assert client.post(path, json=body | {'skill_scripts': 'true'}, headers=headers).status_code == 422
        response = client.post(path, json=body | {'skill_scripts': True}, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()['permission']['skill_scripts'] is True
        assert runtime.task(task)['status'] == 'blocked'


@pytest.mark.parametrize('target,grant,read_grant,active,allowed', [
    ('own', True, True, True, True),
    ('other', True, True, True, False),
    ('link', True, True, True, False),
    ('own', False, True, True, False),
    ('own', True, False, True, False),
    ('own', True, True, False, False),
    ('own', True, True, 'expired', False),
    ('replaced', True, True, True, False),
])
def test_script_work_files_are_readable_only_under_current_task_grant(
        tmp_path, target, grant, read_grant, active, allowed):
    from personal_ai.adapters.pi.model import PiModelAdapter
    from personal_ai.capabilities.skill_shell import SkillShell
    from personal_ai.policy import PolicyReview

    work = tmp_path / 'work'
    scratch = work / '.skill-work' / '1'
    scratch.mkdir(parents=True)
    own = scratch / 'result.md'
    own.write_text('本任务产物')
    other = work / '.skill-work' / '2' / 'result.md'
    other.parent.mkdir()
    other.write_text('另一任务产物')
    link = scratch / 'link.md'
    link.symlink_to(other)
    paths = {'own': own, 'other': other, 'link': link, 'replaced': own}
    if target == 'replaced':
        scratch.rename(work / 'original-scratch')
        scratch.symlink_to(other.parent, target_is_directory=True)
    (tmp_path / 'approved-input.txt').write_text('批准的输入')
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('检查任务产物')
    session = runtime.create_session(task)
    permission = PermissionBroker()
    permission.authorize({'shell.command'} | ({'document.read'} if read_grant else set()),
                         expires_at=deadline(), skill_scripts=grant,
                         read_files=frozenset({str(tmp_path / 'approved-input.txt')}) if read_grant else None)
    if not active:
        permission.revoke()
    elif active == 'expired':
        permission.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    runtime.set_permission(task, permission)
    policy = PolicyReview(allowed_roots=(work,), skill_shell=SkillShell(scratch, tmp_path, ()))
    adapter = PiModelAdapter(None)
    adapter.bind_runtime(task_id=task, session_id=session, runtime=runtime, policy=policy, permission=permission)
    adapter._active_tools = ('read',)
    decision = asyncio.run(adapter._review({'tool': 'read', 'tool_call_id': 'read-work-file',
                                'arguments': {'path': str(paths[target])}}))
    assert decision['allowed'] is allowed
    assert permission.read_roots == frozenset()
    assert runtime.permission_broker(task).read_roots == frozenset()
