"""本地审批边界。没有模型请求或容器调用。"""
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from personal_ai.capabilities import ToolRegistry
from personal_ai.persistence.database import StateConflict, Store
from personal_ai.policy import PermissionBroker, PolicyReview
from personal_ai.policy.smart import office_profile
from personal_ai.runtime import RuntimeService, RuntimeStore
from personal_ai.runtime.contracts import ToolCall
from personal_ai.runtime.docker_sandbox import DockerSandbox


@pytest.fixture
def scene(tmp_path):
    root = tmp_path / 'office'
    source = root / '.skills/xlsx'
    (source / 'scripts').mkdir(parents=True)
    (source / 'SKILL.md').write_text('---\nname: xlsx\n---\n# 生成工作簿')
    (source / 'outpost-office-v1').write_text('xlsx')
    (source / 'scripts/outpost.py').write_text('print(42)')
    (root / 'outpost.py').write_text('print(42)')
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    sandbox = DockerSandbox('sha256:' + 'a' * 64, state=tmp_path, office_image='sha256:' + 'b' * 64)
    profile = office_profile(sandbox, root)
    task = runtime.create_task('制作表格', skill_scope='installed', skill_version='fixture')
    session = runtime.create_session(task)
    service = RuntimeService(runtime, lambda: pytest.fail('审批不能启动模型'),
                             policy_factory=lambda: PolicyReview(docker_sandbox=sandbox),
                             permission_factory=PermissionBroker)

    def approve(paths=(), digest=None):
        broker = PermissionBroker('authorized', frozenset({'document.read'}),
                                  datetime.now(timezone.utc) + timedelta(minutes=25),
                                  read_files=frozenset({str(source / 'SKILL.md')}),
                                  read_roots=frozenset(map(str, paths)))
        runtime.set_permission(task, broker)
        return service._approve_office(task, session, broker, digest or profile['packages']['xlsx'],
                                       [(str(path), None) for path in paths])

    return runtime, service, sandbox, profile, task, session, approve


def allowed(broker, command="python scripts/outpost.py '{}'"):
    args = {'command': command, 'cwd': '/workspace', 'timeout': 120}
    return broker.review(ToolCall('call', 'bash', args), ToolRegistry().get('bash')).allowed


def test_only_selected_profile_and_image(scene, tmp_path):
    runtime, _, sandbox, profile, task, _, approve = scene
    assert not allowed(approve())
    with pytest.raises(ValueError):
        runtime.project_permission_mode('smart')
    runtime.project_permission_mode('smart', profile=profile)
    assert not allowed(approve(digest='new-version'))
    sandbox.office_image = sandbox.image
    assert not allowed(approve())
    assert runtime.events(task)[-1]['type'] == 'smart_office_skipped'
    (tmp_path / 'office/.skills/xlsx/scripts/outpost.py').write_text('changed')
    with pytest.raises(ValueError):
        office_profile(sandbox, tmp_path / 'office')


def test_grant_is_not_a_general_shell_permission(scene):
    runtime, _, _, profile, task, session, approve = scene
    runtime.project_permission_mode('smart', profile=profile)
    broker = approve()
    assert allowed(broker) and allowed(broker)
    assert timedelta(hours=5) < broker.expires_at - datetime.now(timezone.utc) <= timedelta(hours=6)
    assert not runtime.permission_broker(task).skill_scripts
    with pytest.raises(StateConflict):
        runtime.set_permission(task, broker)
    assert not runtime.office_grant_valid(task, session + 1)
    assert not RuntimeStore(Store(runtime.store.path)).office_grant_valid(task, session)
    for command in ('pwd', 'python scripts/recalc.py file', 'python -c print(1)', 'node scripts/outpost.py',
                    "python scripts/outpost.py '{}' other", "python scripts/outpost.py '[]'",
                    """python scripts/outpost.py '{"inputs":["/inputs/file-001.xlsx"]}'"""):
        assert not allowed(broker, command)
    runtime.project_permission_mode('interactive')
    assert not allowed(broker)
    runtime.project_permission_mode('smart', profile=profile)
    assert not allowed(broker)


def test_files_and_deadline(scene, tmp_path):
    runtime, _, _, profile, task, session, approve = scene
    runtime.project_permission_mode('smart', profile=profile)
    assert not allowed(approve([tmp_path]))
    secret = tmp_path / '.ssh/secret.xlsx'
    secret.parent.mkdir()
    secret.write_text('private')
    assert not allowed(approve([secret]))
    file = tmp_path / '样本.xlsx'
    file.write_text('before')
    broker = approve([file])
    assert broker.expires_at == runtime.permission_broker(task).expires_at
    assert allowed(broker, """python scripts/outpost.py '{"inputs":["/inputs/file-001.xlsx"]}'""")
    assert not allowed(broker, """python scripts/outpost.py '{"inputs":["/inputs/file-002.xlsx"]}'""")
    file.write_text('changed')
    assert not allowed(broker)
    broker = approve([file])
    runtime.office_grants[task] = replace(runtime.office_grants[task], expires_at=datetime.now(timezone.utc))
    assert not runtime.office_grant_valid(task, session)
    assert not allowed(broker)


def test_revoke_does_not_save_temporary_capabilities(scene):
    runtime, service, _, profile, task, session, approve = scene
    runtime.project_permission_mode('smart', profile=profile)
    broker = approve()
    service._permissions[task] = broker
    service._sessions[task] = session
    service._jobs[task] = object()
    assert asyncio.run(service.revoke(task))
    assert not allowed(broker)
    saved = runtime.permission(task)
    assert saved['state'] == 'revoked' and not saved['skill_scripts'] and 'shell.command' not in saved['capabilities']


def test_office_current_directory_prefix(scene, tmp_path):
    import json
    import shlex
    from personal_ai.adapters.pi.model import _office_command

    runtime, _, _, profile, _, _, approve = scene
    runtime.project_permission_mode('smart', profile=profile)
    broker = approve()
    workspace = tmp_path / '工作 空间'
    workspace.mkdir()
    prefix = f'cd {shlex.quote(str(workspace))} && '
    direct = shlex.join(['python', 'scripts/outpost.py', json.dumps({'title': "A && B's"})])
    assert _office_command(prefix + direct, workspace) == direct
    assert allowed(broker, _office_command(prefix + direct, workspace))
    assert not allowed(broker, prefix + direct)
    unauthorized = shlex.join(['python', 'scripts/outpost.py', json.dumps({'inputs': ['/inputs/secret.xlsx']})])
    assert not allowed(broker, _office_command(prefix + unauthorized, workspace))
    for command in ('cd .. && ' + direct, 'cd $PWD && ' + direct, f'cd {tmp_path} && ' + direct,
                    prefix + 'ls', prefix + 'python scripts/other.py \'{}\'', prefix + 'python scripts/outpost.py \'[]\'',
                    prefix + direct + ' && pwd', prefix + direct + '|cat', prefix + direct + '>x',
                    prefix + direct + '$(pwd)', prefix + direct + '\nls'):
        assert _office_command(command, workspace) == command
        assert not allowed(broker, command)
    alias = tmp_path / 'alias'
    alias.symlink_to(workspace)
    command = f'cd {alias} && {direct}'
    assert _office_command(command, alias) == command
