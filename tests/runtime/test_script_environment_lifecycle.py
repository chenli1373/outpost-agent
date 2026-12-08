"""运行环境准备／取消／任务绑定的真实文件与线程回归，不调用模型。"""
import asyncio
from datetime import datetime, timezone
from pathlib import Path
import shutil
from threading import Event

import pytest

from personal_ai.artifacts.script_environment import ScriptEnvironmentError, ScriptEnvironmentCancelled
from personal_ai.capabilities.skill_shell import SkillShell, ScriptRuntime
from personal_ai.domain.calls import ToolCall
from personal_ai.persistence.database import Store, StateConflict
from personal_ai.persistence.repositories.runtime import RuntimeStore
from personal_ai.policy import PermissionBroker
from personal_ai.runtime.script_environment import RuntimeScriptEnvironments


def authorized_task(runtime):
    task = runtime.create_task('脚本任务')
    session = runtime.create_session(task)
    permission = PermissionBroker()
    permission.authorize({'shell.command'}, expires_at=datetime.max.replace(tzinfo=timezone.utc), skill_scripts=True)
    runtime.set_permission(task, permission)
    return task, session


@pytest.fixture
def setup(tmp_path, monkeypatch):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task, session = authorized_task(runtime)
    source = tmp_path / 'original'
    source.mkdir()
    executable = source / 'python'
    executable.write_bytes(b'fixture executable')
    libraries = source / 'lib'
    libraries.mkdir()
    (libraries / 'lib.so').write_bytes(b'fixture library')
    shell = SkillShell(tmp_path / 'workspace', tmp_path / 'skill', (ScriptRuntime('python', executable),))
    monkeypatch.setattr(SkillShell, 'runtime_sources', lambda _: {Path('/lib'): libraries, executable: executable})
    monkeypatch.setattr('personal_ai.runtime.script_environment.script_launcher_identity',
                        lambda: {'path': '/usr/bin/bwrap', 'sha256': 'launcher', 'kernel': 'fixture'})
    return runtime, task, session, shell, source


def test_prepare_reuses_generation_and_restart_loads_original_after_host_deletion(setup, monkeypatch):
    runtime, task, _, shell, source = setup

    async def run():
        manager = RuntimeScriptEnvironments(runtime)
        capture = manager.cache.capture
        captured = []

        def record(*args, **kwargs):
            captured.append(True)
            return capture(*args, **kwargs)

        monkeypatch.setattr(manager.cache, 'capture', record)
        first, binding = await manager.prepare(task, shell)
        second_task, _ = authorized_task(runtime)
        second, second_binding = await manager.prepare(second_task, shell)
        assert second.frozen_environment == first.frozen_environment
        assert second_binding == binding and len(captured) == 1
        shutil.rmtree(source)
        reopened = RuntimeStore(runtime.store)
        restored, saved = await RuntimeScriptEnvironments(reopened).prepare(task, shell)
        assert restored.frozen_environment == first.frozen_environment
        assert saved == binding == reopened.script_runtime_binding(task)
        assert restored.runtimes[0].executable == shell.runtimes[0].executable
    asyncio.run(run())


def test_cancel_waits_for_copy_thread_and_repeated_cancel_never_binds(setup, monkeypatch):
    runtime, task, _, shell, _ = setup
    entered, observed_cancel, release, exited = Event(), Event(), Event(), Event()

    async def run():
        manager = RuntimeScriptEnvironments(runtime)

        def copying(*args, cancelled, **kwargs):
            entered.set()
            assert cancelled.wait(5)
            observed_cancel.set()
            assert release.wait(5)
            exited.set()
            raise ScriptEnvironmentCancelled('夹具取消')

        monkeypatch.setattr(manager.cache, 'capture', copying)
        pending = asyncio.create_task(manager.prepare(task, shell))
        assert await asyncio.to_thread(entered.wait, 5)
        pending.cancel()
        assert await asyncio.to_thread(observed_cancel.wait, 5)
        pending.cancel()
        await asyncio.sleep(0)
        assert not pending.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert exited.is_set()
        assert runtime.script_runtime_binding(task) is None
        assert not manager._lock.locked()
    asyncio.run(run())


def test_revoked_permission_while_preparing_does_not_bind(setup, monkeypatch):
    runtime, task, _, shell, _ = setup
    entered, release = Event(), Event()

    async def run():
        manager = RuntimeScriptEnvironments(runtime)
        capture = manager.cache.capture

        def copying(*args, **kwargs):
            entered.set()
            assert release.wait(5)
            return capture(*args, **kwargs)

        monkeypatch.setattr(manager.cache, 'capture', copying)
        pending = asyncio.create_task(manager.prepare(task, shell))
        assert await asyncio.to_thread(entered.wait, 5)
        runtime.set_permission(task, PermissionBroker())
        release.set()
        with pytest.raises(StateConflict, match='授权已失效'):
            await pending
        assert runtime.script_runtime_binding(task) is None
    asyncio.run(run())


def test_legacy_script_history_is_not_backfilled(setup, monkeypatch):
    runtime, task, session, shell, _ = setup
    runtime.record_tool_call(task, session, ToolCall('old', 'bash'), status='dispatched',
                             script_environment={'digest': 'legacy'})
    manager = RuntimeScriptEnvironments(runtime)
    monkeypatch.setattr(manager.cache, 'capture', lambda *a, **k: pytest.fail('不能捕获新环境冒充旧环境'))
    with pytest.raises(StateConflict, match='不能补造'):
        asyncio.run(manager.prepare(task, shell))
    assert runtime.script_runtime_binding(task) is None


@pytest.mark.parametrize('change', ['launcher', 'missing', 'bytes'])
def test_restart_rejects_changed_launcher_and_unavailable_frozen_files(setup, monkeypatch, change):
    runtime, task, _, shell, _ = setup

    async def run():
        manager = RuntimeScriptEnvironments(runtime)
        prepared, binding = await manager.prepare(task, shell)
        if change == 'launcher':
            monkeypatch.setattr('personal_ai.runtime.script_environment.script_launcher_identity', lambda: {'sha256': 'changed'})
        elif change == 'missing':
            shutil.rmtree(prepared.frozen_environment.root)
        else:
            path = prepared.frozen_environment.mounts()[shell.runtimes[0].executable]
            path.write_bytes(b'changed snapshot')
        with pytest.raises(ScriptEnvironmentError):
            await RuntimeScriptEnvironments(runtime).prepare(task, shell)
        assert runtime.script_runtime_binding(task) == binding
    asyncio.run(run())


def test_binding_cannot_replace_task_environment(setup):
    runtime, task, _, shell, _ = setup
    _, binding = asyncio.run(RuntimeScriptEnvironments(runtime).prepare(task, shell))
    with pytest.raises(StateConflict, match='不能替换'):
        runtime.bind_script_runtime(task, binding | {'digest': 'another'})
    assert runtime.script_runtime_binding(task) == binding


def test_adapter_cancel_during_prepare_never_reaches_model(setup, tmp_path, monkeypatch):
    from personal_ai.adapters.pi.model import PiModelAdapter
    from personal_ai.adapters.pi.runner import PiRunner
    from personal_ai.capabilities import PI_TOOL_BINDINGS
    from personal_ai.domain.session import Message
    from personal_ai.policy import PolicyReview

    runtime, task, session, shell, _ = setup
    started = Event()

    async def run():
        adapter = PiModelAdapter(PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=tmp_path))
        adapter.bind_runtime(task_id=task, session_id=session, runtime=runtime,
                             policy=PolicyReview(allowed_roots=(tmp_path,)), permission=runtime.permission_broker(task))
        manager = RuntimeScriptEnvironments(runtime)
        adapter.bind_script_environments(manager)
        monkeypatch.setattr(adapter, '_prepare_skill_shell', lambda: shell)

        def copying(*args, cancelled, **kwargs):
            started.set()
            assert cancelled.wait(5)
            raise ScriptEnvironmentCancelled('取消')

        monkeypatch.setattr(manager.cache, 'capture', copying)
        monkeypatch.setattr(adapter, '_send_once', lambda *a: pytest.fail('取消后不能派发模型'))
        pending = asyncio.create_task(adapter.send([Message('user', '运行脚本')], PI_TOOL_BINDINGS))
        assert await asyncio.to_thread(started.wait, 5)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert runtime.script_runtime_binding(task) is None
        assert any(event['type'] == 'script_environment_cancelled' for event in runtime.events(task))
        await adapter.close()
    asyncio.run(run())


def test_environment_diagnosis_preserves_failure_detail_without_proposing_skill_patch(setup):
    from personal_ai.runtime import RuntimeService
    from personal_ai.interfaces.cli.status import format_runtime_status

    runtime, task, session, _, _ = setup
    runtime.event(task, session, 'script_environment_failed', {'detail': '旧执行没有冻结运行环境'})
    runtime.finish(task, session, 'blocked', reason='script_environment_unavailable')
    service = RuntimeService(runtime, lambda: pytest.fail('诊断不调用模型'))
    diagnosis = service.diagnose(task)
    assert diagnosis['repair_layer'] == 'none'
    assert '旧执行没有冻结运行环境' in diagnosis['next_action']
    assert '本轮未发出模型请求' in format_runtime_status(service.status(task))


@pytest.mark.parametrize('action', ['resume', 'cancel'])
def test_pause_during_preparation_keeps_task_paused_and_releases_execution_slot(setup, tmp_path, monkeypatch, action):
    from personal_ai.adapters.pi.model import PiModelAdapter
    from personal_ai.adapters.pi.runner import PiRunner, WorkerResult
    from personal_ai.policy import PolicyReview
    from personal_ai.runtime import RuntimeService

    runtime, _, _, shell, _ = setup
    entered, release = Event(), Event()
    sent = []

    async def run():
        def permission():
            broker = PermissionBroker()
            broker.authorize({'shell.command'}, expires_at=datetime.max.replace(tzinfo=timezone.utc), skill_scripts=True)
            return broker

        def factory():
            adapter = PiModelAdapter(PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=tmp_path))
            monkeypatch.setattr(adapter, '_prepare_skill_shell', lambda: shell)

            async def dispatch(*args):
                sent.append(adapter._task_id)
                return WorkerResult(text='完成')

            monkeypatch.setattr(adapter, '_send_once', dispatch)
            return adapter

        service = RuntimeService(runtime, factory, max_concurrency=1, permission_factory=permission,
                                 policy_factory=lambda: PolicyReview(allowed_roots=(tmp_path,)))
        capture = service.script_environments.cache.capture

        def copying(*args, **kwargs):
            entered.set()
            assert release.wait(5)
            return capture(*args, **kwargs)

        monkeypatch.setattr(service.script_environments.cache, 'capture', copying)
        first = await service.submit('首次准备')
        assert await asyncio.to_thread(entered.wait, 5)
        assert await service.pause(first.task_id)
        release.set()
        for _ in range(200):
            if runtime.script_runtime_binding(first.task_id) is not None:
                break
            await asyncio.sleep(0.01)
        assert runtime.script_runtime_binding(first.task_id) is not None
        assert runtime.task(first.task_id)['status'] == 'paused'
        assert not sent
        second = await service.submit('另一项任务可以继续')
        assert (await asyncio.wait_for(service.wait(second.task_id), 3)).status == 'completed'
        assert sent == [second.task_id]
        if action == 'resume':
            assert await service.resume(first.task_id)
            assert (await service.wait(first.task_id)).status == 'completed'
            assert sent == [second.task_id, first.task_id]
        else:
            assert await service.cancel(first.task_id)
            assert runtime.task(first.task_id)['status'] == 'cancelled'
            assert sent == [second.task_id]
        assert service._slots._value == 1
        await service.shutdown()
    asyncio.run(run())
