from dataclasses import replace
from datetime import datetime, timezone
import os
from pathlib import Path

import pytest

from personal_ai.capabilities import ToolRegistry
from personal_ai.persistence.database import Store
from personal_ai.policy import PermissionBroker, PolicyReview
from personal_ai.policy.project_checks import ProjectCheck
from personal_ai.policy.smart import smart_profile
from personal_ai.runtime import RuntimeService, RuntimeStore
from personal_ai.runtime.contracts import ToolCall
from personal_ai.runtime.docker_sandbox import DockerSandbox

NODE = 'node --test tests/test.cjs --inputs lib.cjs'
PYTHON = 'python -m unittest test_calc.py --inputs calc.py'


@pytest.fixture
def scene(tmp_path):
    root = tmp_path / 'project'
    (root / 'tests').mkdir(parents=True)
    (root / 'tests/test.cjs').write_text('test')
    (root / 'lib.cjs').write_text('value')
    sandbox = DockerSandbox('sha256:' + 'a' * 64, state=tmp_path)
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    service = RuntimeService(runtime, lambda: pytest.fail('unexpected model'),
                             permission_factory=PermissionBroker, policy_factory=PolicyReview)
    service.directory_trust(root, 'always')
    profile = smart_profile(sandbox, tmp_path)
    runtime.project_permission_mode('smart', profile=profile)

    def bind(choice='saved', scheduled=False, checks=True):
        access = service._project_access_record(service._directory_access(root, choice), scheduled=scheduled)
        return service._project_permission(PermissionBroker(), 1, root, access, checks=checks)

    return root, service, sandbox, profile, bind


def permitted(broker, command=NODE):
    return broker.review(ToolCall('id', 'bash', {'command': command}), ToolRegistry().get('bash')).allowed


@pytest.mark.parametrize('command', [
    'node --test', 'node --test --eval', 'node --test /tmp/demo.js', 'node --test ../demo.js',
    'node --test tests/../demo.js', 'node --test .git/demo.js', 'node --test demo.js; pwd',
    'node --test demo.js --inputs .env.json', 'node --test demo.js --inputs credentials.json',
    'python -c pass', 'python -m unittest test.py && echo ok', 'node --eval main.js',
    'node --test demo.js --inputs', 'node --test demo.js --inputs demo.js', 'node --check file.py',
    'python -m unittest test.py --inputs ' + ' '.join(f'x{i}.py' for i in range(32)),
])
def test_reject_unscoped_checks(command):
    assert ProjectCheck.parse({'command': command}) is None


def test_grants_cannot_survive_mode_or_trust_changes(scene):
    root, service, sandbox, profile, bind = scene
    broker = bind()
    assert permitted(broker) and not permitted(broker, 'pwd')
    assert not permitted(bind(scheduled=True)) and not permitted(bind(checks=False))
    assert not permitted(bind(service.directory_identity(root)))
    assert not permitted(replace(broker, project_grant=replace(
        broker.project_grant, deadline=datetime.now(timezone.utc))))
    assert not permitted(replace(broker, state='revoked'))
    assert not broker.capabilities
    service.runtime.project_permission_mode('interactive')
    assert not permitted(broker)
    service.runtime.project_permission_mode('smart', profile=profile)
    assert not permitted(broker)
    fresh = bind()
    assert permitted(fresh)
    service.directory_trust(root, 'revoke')
    service.directory_trust(root, 'always')
    assert not permitted(fresh)
    service.runtime.project_permission_mode('smart', profile={'image': 'x', 'packages': {}})
    assert not permitted(bind())


def test_images_are_pinned_and_python_is_optional(scene):
    root, service, sandbox, profile, bind = scene
    grant = bind().project_grant
    py = ProjectCheck.parse({'command': PYTHON})
    js = ProjectCheck.parse({'command': 'node --check lib.cjs'})
    assert js.matches(grant, sandbox) and not py.matches(grant, sandbox)
    assert not js.matches(grant, None)
    sandbox.office_image = 'sha256:' + 'b' * 64
    current = smart_profile(sandbox, root)
    assert profile['fingerprint'] != current['fingerprint']
    service.runtime.project_permission_mode('smart', profile=current)
    new = bind().project_grant
    assert py.matches(new, sandbox)
    sandbox.office_image, sandbox.image = sandbox.image, sandbox.office_image
    assert not js.matches(new, sandbox) and not py.matches(new, sandbox)


@pytest.mark.parametrize('unsafe', ['symlink', 'parent', 'hardlink', 'large', 'private', 'fifo', 'missing', None])
def test_only_copy_selected_sources(scene, tmp_path, unsafe):
    root, _, sandbox, _, bind = scene
    policy = PolicyReview(additional_read_paths=(root,), project_checks=True, docker_sandbox=sandbox)
    call = ToolCall('id', 'bash', {'command': NODE})
    registry = ToolRegistry()
    check = policy.review(call, registry.get('bash')).project_check
    assert check.argv == ('/usr/local/bin/node', '--test', 'tests/test.cjs')
    assert not policy.review(ToolCall('id', 'bash', {'command': NODE, 'timeout': 121}), registry.get('bash')).allowed
    source = root / 'lib.cjs'
    other = root / 'ignored.cjs'
    other.write_text('private')
    if unsafe == 'private':
        policy.private_roots = (source,)
    elif unsafe == 'large':
        source.write_bytes(b'x' * (1024 * 1024 + 1))
    elif unsafe == 'parent':
        (root / 'tests').rename(root / 'moved')
        (root / 'tests').symlink_to(root / 'moved')
    elif unsafe:
        source.unlink()
        if unsafe == 'symlink':
            source.symlink_to(other)
        if unsafe == 'hardlink':
            source.hardlink_to(other)
        if unsafe == 'fifo':
            os.mkfifo(source)
    inputs = tmp_path / 'inputs'
    if unsafe:
        with pytest.raises((ValueError, OSError)):
            check.stage(inputs, bind(), policy, registry.get('read'))
    else:
        hashes = check.stage(inputs, bind(), policy, registry.get('read'))
        assert set(hashes) == set(check.files)
        assert not (inputs / other.name).exists()
        source.write_text('changed')
        assert (inputs / source.name).read_text() == 'value'


@pytest.mark.parametrize('revoke', [True, False])
def test_sandbox_result_rechecked_before_release(scene, tmp_path, monkeypatch, revoke):
    import asyncio
    from types import SimpleNamespace
    from personal_ai.adapters.pi.model import PiModelAdapter
    from personal_ai.runtime.docker_sandbox import SandboxResult

    root, service, sandbox, _, bind = scene
    calls = []
    monkeypatch.setattr('personal_ai.runtime.docker_sandbox.os.getuid', lambda: 1000)

    async def docker(*args, timeout):
        calls.append(args)
        if args[1] == 'exec':
            if revoke:
                service.directory_trust(root, 'revoke')
            return SandboxResult(1, 'sample failed', False)
        return SandboxResult(0, '', False)

    monkeypatch.setattr(sandbox, '_docker', docker)
    adapter = PiModelAdapter(SimpleNamespace(state=tmp_path))
    adapter._policy = PolicyReview(additional_read_paths=(root,), project_checks=True, docker_sandbox=sandbox)
    adapter._permission = bind()
    adapter._turn_registry = ToolRegistry()
    args = {'command': NODE}
    adapter._pi_tool_arguments['check'] = args
    adapter._sandbox_approvals['check'] = (None, ProjectCheck.parse(args), None)
    result = asyncio.run(adapter._execute_sandbox_command('check'))
    assert result['status'] == 'failed'
    assert ('sample failed' in result['text']) is not revoke
    create = next(args for args in calls if args[1] == 'create')
    assert create.count('--mount') == 1 and '--network=none' in create
    assert create[create.index('--mount') + 1].endswith('target=/inputs,readonly')
    source = create[create.index('--mount') + 1].split('source=')[1].split(',')[0]
    assert not Path(source).is_relative_to(root)
    assert not list(tmp_path.glob('project-check-*'))
    assert not asyncio.run(adapter._execute_sandbox_command('check'))['allowed']
