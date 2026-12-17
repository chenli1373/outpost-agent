import asyncio
import os

import pytest

from personal_ai.runtime.docker_sandbox import DockerSandbox, DockerSandboxTurn, SandboxError, SandboxResult


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr('personal_ai.runtime.docker_sandbox.os.getuid', lambda: 1000)
    for name in ('inputs', 'work', 'outputs'):
        (tmp_path / name).mkdir()
    runtime = DockerSandbox('sha256:' + 'a' * 64, state=tmp_path)
    calls = []

    async def docker(*args, timeout):
        calls.append(args)
        if args[1] == 'exec' and args[3] == 'wait':
            await asyncio.sleep(timeout)
            raise TimeoutError
        return SandboxResult(0, '', False)

    monkeypatch.setattr(runtime, '_docker', docker)
    return runtime, calls


def test_authorization_and_reuse(sandbox, tmp_path):
    runtime, calls = sandbox

    async def run():
        with pytest.raises(SandboxError, match='授权已失效'):
            async with runtime.phase(tmp_path, authorize=lambda: False):
                pytest.fail('未授权命令进入执行阶段')
        assert calls == []
        allowed = True
        async with runtime.phase(tmp_path, authorize=lambda: allowed) as phase:
            await phase.run(['pwd'])
            await phase.run(['printf', '%s', 'result'])
            allowed = False
            with pytest.raises(SandboxError, match='授权已失效'):
                await phase.run(['pwd'])

    asyncio.run(run())
    assert [args[1] for args in calls] == ['ls', 'create', 'start', 'exec', 'exec', 'rm']
    listing, create, start, first, second, remove = calls
    assert listing[-1] == f'label={runtime._owner_label}' and runtime._owner_label in create
    assert start[2] == first[2] == second[2] == remove[3]
    assert {'--network=none', '--runtime=outpost-gvisor', '--read-only', '--pull=never',
            f'type=bind,source={tmp_path}/inputs,target=/inputs,readonly'} <= set(create)


@pytest.mark.parametrize('cancel', (False, True))
def test_timeout_or_cancellation_removes_container_and_releases_slot(sandbox, tmp_path, cancel):
    runtime, calls = sandbox

    async def run():
        async def execute():
            async with runtime.phase(tmp_path, authorize=lambda: True) as phase:
                await phase.run(['wait'], timeout=0.01 if not cancel else 30)

        task = asyncio.create_task(execute())
        if cancel:
            async with asyncio.timeout(1):
                while not any(args[1] == 'exec' for args in calls):
                    await asyncio.sleep(0)
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
            await task
        assert [args[1] for args in calls] == ['ls', 'create', 'start', 'exec', 'rm']
        async with asyncio.timeout(1):
            async with runtime.phase(tmp_path, authorize=lambda: True):
                pass
        assert [args[1] for args in calls] == ['ls', 'create', 'start', 'exec', 'rm', 'create', 'start', 'rm']

    asyncio.run(run())


def test_first_execution_cleans_up_only_containers_owned_by_same_state(sandbox, tmp_path, monkeypatch):
    runtime, calls = sandbox
    previous_id = 'e' * 64
    stub = runtime._docker

    async def docker(*args, timeout):
        result = await stub(*args, timeout=timeout)
        if args[1] == 'ls':
            assert args[-1] == f'label={runtime._owner_label}'
            return SandboxResult(0, previous_id + '\n', False)
        return result

    monkeypatch.setattr(runtime, '_docker', docker)

    async def run():
        async with runtime.phase(tmp_path, authorize=lambda: True):
            pass

    asyncio.run(run())
    assert [args[1] for args in calls] == ['ls', 'rm', 'create', 'start', 'rm']
    assert calls[1][-1] == previous_id


def test_turn_reuses_container_then_reopens_same_directory_after_idle(sandbox, tmp_path):
    runtime, calls = sandbox

    async def run():
        turn = DockerSandboxTurn(runtime, tmp_path)
        seen = []

        async def command(name):
            await turn.run([name], timeout=1, authorize=lambda: True, on_started=lambda: seen.append(name))

        try:
            await command('pwd')
            turn.idle_seconds = 0
            await command('printf')
            idle_check = turn._idle
            await idle_check
            assert [args[1] for args in calls] == ['ls', 'create', 'start', 'exec', 'exec', 'rm']
            await command('pwd')
        finally:
            await turn.close()
        assert seen == ['pwd', 'printf', 'pwd']

    asyncio.run(run())
    creates = [args for args in calls if args[1] == 'create']
    assert len(creates) == 2
    assert creates[0][creates[0].index('--name') + 1] != creates[1][creates[1].index('--name') + 1]
    assert [arg for arg in creates[0] if arg.startswith('type=bind,')] == [
        arg for arg in creates[1] if arg.startswith('type=bind,')]
    assert not list(tmp_path.glob('sandbox-*'))


@pytest.mark.skipif(not os.getenv('OUTPOST_TEST_SANDBOX_IMAGE_ID'), reason='需要本地 gVisor 镜像')
def test_real_idle_release_and_reactivation(tmp_path, monkeypatch):
    monkeypatch.setenv('OUTPOST_SANDBOX_IMAGE_ID', os.environ['OUTPOST_TEST_SANDBOX_IMAGE_ID'])
    runtime = DockerSandbox.from_environment(state=tmp_path)

    async def run():
        turn = DockerSandboxTurn(runtime, tmp_path)

        async def command():
            result = await turn.run(['pwd'], timeout=10, authorize=lambda: True, on_started=None)
            assert result.exit_code == 0 and result.output.strip() == '/work'
            assert runtime.status()['status'] == 'warm'
            return runtime._cleanup_pending

        try:
            first = await command()
            await asyncio.sleep(1)
            assert first and first == await command()
            started = asyncio.get_running_loop().time()
            await asyncio.wait_for(asyncio.shield(turn._idle), timeout=85)
            assert asyncio.get_running_loop().time() - started >= 60
            assert runtime.status()['status'] == 'standby'
            check = await runtime._docker('container', 'ls', '-aq', '--filter',
                                          f'label={runtime._owner_label}', timeout=10)
            assert check.exit_code == 0 and not check.output.strip()
            assert first != await command()
        finally:
            await turn.close()

    asyncio.run(run())


def test_default_is_passive_and_configuration_errors_are_deferred(tmp_path, monkeypatch):
    monkeypatch.delenv('OUTPOST_SANDBOX_IMAGE_ID', raising=False)
    calls = []

    async def docker(*args, timeout):
        calls.append(args)
        raise FileNotFoundError

    monkeypatch.setattr(DockerSandbox, '_docker', staticmethod(docker))
    sandbox = DockerSandbox.from_environment(state=tmp_path)
    assert sandbox.image.startswith('sha256:')
    assert sandbox.status() == {'status': 'standby', 'idle_seconds': 60, 'remaining_seconds': None}
    assert not calls and not list(tmp_path.iterdir())

    async def command(runtime, allowed):
        turn = DockerSandboxTurn(runtime, tmp_path)
        try:
            await turn.run(['pwd'], timeout=1, authorize=lambda: allowed, on_started=None)
        finally:
            await turn.close()

    with pytest.raises(SandboxError, match='授权'):
        asyncio.run(command(sandbox, False))
    monkeypatch.setenv('OUTPOST_SANDBOX_IMAGE_ID', 'untrusted:latest')
    invalid = DockerSandbox.from_environment(state=tmp_path)
    with pytest.raises(SandboxError, match='固定'):
        asyncio.run(command(invalid, True))
    assert not calls and invalid.status()['status'] == 'unavailable'
    with pytest.raises(FileNotFoundError):
        asyncio.run(command(sandbox, True))
    assert [args[1] for args in calls] == ['ls']
    assert sandbox.status()['status'] == 'unavailable'


def test_idle_timer_is_reset_and_never_interrupts_running_command(sandbox, tmp_path, monkeypatch):
    runtime, calls = sandbox
    stub = runtime._docker

    async def docker(*args, timeout):
        result = await stub(*args, timeout=timeout)
        if args[1] == 'exec' and args[3] == 'printf':
            await asyncio.sleep(0.05)
            assert runtime.status()['status'] == 'running'
            assert not any(call[1] == 'rm' for call in calls)
        return result

    monkeypatch.setattr(runtime, '_docker', docker)

    async def run():
        turn = DockerSandboxTurn(runtime, tmp_path)
        turn.idle_seconds = 0.02
        try:
            for command in ('pwd', 'printf'):
                await turn.run([command], timeout=1, authorize=lambda: True, on_started=None)
            assert runtime.status()['status'] == 'warm'
            assert runtime.status()['remaining_seconds'] == 1
            await turn.suspend()
            assert runtime.status()['status'] == 'standby'
            assert not runtime._slot.locked()
            await turn.run(['pwd'], timeout=1, authorize=lambda: True, on_started=None)
        finally:
            await turn.close()
        assert [call[1] for call in calls] == ['ls', 'create', 'start', 'exec', 'exec', 'rm',
                                              'create', 'start', 'exec', 'rm']

    asyncio.run(run())


def test_start_script_does_not_contact_docker(tmp_path):
    from pathlib import Path
    import shutil
    import subprocess

    script = tmp_path / 'outpost.sh'
    shutil.copy(Path(__file__).resolve().parents[2] / 'outpost.sh', script)
    (tmp_path / '.env').touch()
    for name in ('.venv/bin/python', 'node_modules/.bin/node', 'uv'):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to('/bin/true')
    for name in ('sudo', 'systemctl', 'docker'):
        path = tmp_path / name
        path.write_text('#!/bin/sh\necho "$0" >> probes\nexit 1\n')
        path.chmod(0o755)
    subprocess.run(['bash', script], cwd=tmp_path, env={'PATH': f'{tmp_path}:/usr/bin:/bin'}, check=True)
    assert not (tmp_path / 'probes').exists()
