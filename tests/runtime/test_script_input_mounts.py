"""材料挂载生命周期的工程回归，不代表模型或 RSI 业务验收。"""

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from personal_ai.adapters.pi.model import PiModelAdapter
from personal_ai.adapters.pi.runner import PiRunner, WorkerError, WorkerResult
from personal_ai.artifacts import script_inputs
from personal_ai.capabilities import PI_TOOL_BINDINGS
from personal_ai.domain.calls import ModelProviderError
from personal_ai.persistence.database import Store
from personal_ai.persistence.repositories.runtime import RuntimeStore
from personal_ai.policy import PermissionBroker, PolicyReview
from personal_ai.runtime import Message


@pytest.fixture
def prepared(tmp_path, monkeypatch, small_script_runtime):
    state = tmp_path / 'state'
    state.mkdir()
    work = tmp_path / 'work'
    work.mkdir()
    skill = tmp_path / 'skill'
    skill.mkdir()
    script = skill / 'run.mjs'
    script.write_text('console.log("fixture")')
    source = work / 'input.txt'
    source.write_bytes(b'original\0input')
    runtime = RuntimeStore(Store(state / 'tickets.sqlite3'))
    task = runtime.create_task('输入挂载生命周期')
    session = runtime.create_session(task)
    permission = PermissionBroker()
    permission.authorize({'shell.command', 'document.read'},
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5), skill_scripts=True,
        read_files=frozenset({str(source)}))
    runtime.set_permission(task, permission)
    adapter = PiModelAdapter(PiRunner(state, 'fixture', 'fixture', None, session_cwd=work))
    adapter.bind_runtime(task_id=task, session_id=session, runtime=runtime,
        policy=PolicyReview(allowed_roots=(work,), skill_root=skill), permission=permission)
    monkeypatch.setattr('personal_ai.evaluation.environment.replay_environment', lambda: {'digest': 'fixture'})
    request = {'tool': 'bash', 'tool_call_id': 'script', 'arguments': {'command': 'node run.mjs'}}
    yield adapter, runtime, task, state, source, request
    asyncio.run(adapter.close())


@pytest.mark.parametrize('reuse_session', [False, True])
@pytest.mark.parametrize('outcome', ['success', 'worker_error', 'cancel', 'budget', 'storage_error'])
def test_temporary_input_copies_cleaned_on_all_turn_exits(prepared, monkeypatch, outcome, reuse_session):
    adapter, runtime, task, state, source, request = prepared
    directories = []
    adapter.reuse_session = reuse_session

    async def dispatch(messages, on_dispatch):
        if outcome == 'storage_error':
            def fail_save(*args, **kwargs):
                raise OSError('fixture storage failure')
            monkeypatch.setattr(runtime, 'record_tool_call', fail_save)
        if outcome == 'budget':
            monkeypatch.setattr(runtime, 'reserve_tool_call', lambda *args, **kwargs: False)
        try:
            decision = await adapter._review(request)
        finally:
            directories.extend(state.glob('skill-input-*'))
        assert directories
        if outcome == 'budget':
            assert decision['allowed'] is False
            assert decision['reason'] == 'tool_budget_exhausted'
            return WorkerResult(text='预算已耗尽')
        assert decision['allowed']
        copies = list(directories[0].iterdir())
        assert len(copies) == 1 and copies[0].read_bytes() == source.read_bytes()
        assert copies[0].stat().st_mode & 0o777 == 0o400
        if outcome == 'worker_error':
            raise WorkerError('fixture worker failure')
        if outcome == 'cancel':
            asyncio.current_task().cancel()
            await asyncio.sleep(0)
        return WorkerResult(text='夹具结束')

    monkeypatch.setattr(adapter, '_send_reused' if reuse_session else '_send_once', dispatch)
    async def run():
        if outcome in {'worker_error', 'cancel', 'storage_error'}:
            expected = {'worker_error': ModelProviderError, 'cancel': asyncio.CancelledError,
                        'storage_error': OSError}[outcome]
            with pytest.raises(expected):
                await adapter.send([Message('user', '输入挂载检查')], PI_TOOL_BINDINGS)
        else:
            await adapter.send([Message('user', '输入挂载检查')], PI_TOOL_BINDINGS)

    asyncio.run(run())
    assert directories
    assert not list(state.glob('skill-input-*'))
    assert all(not directory.exists() for directory in directories)
    if outcome in {'success', 'worker_error', 'cancel'}:
        call, = runtime.tool_calls(task)
        # 本夹具未运行脚本，也不制造执行结果，派发状态仍由 Runtime 恢复处理。
        assert call['status'] == 'dispatched'
        saved = runtime.script_input_snapshot(task, call['id'])
        assert saved['manifest'][0]['mount_source'] == 'snapshot'


def test_capture_failure_remains_visible_without_changing_existing_execution_grant(prepared, monkeypatch):
    adapter, runtime, task, state, source, request = prepared
    monkeypatch.setattr(script_inputs, 'capture_script_inputs',
                        lambda paths: (None, [], 'script_input_byte_limit'))
    adapter._active_tools = adapter._granted_tools = ('bash',)
    asyncio.run(adapter._prepare_script_environment())
    decision = asyncio.run(adapter._review(request))
    assert decision['allowed']
    argv = decision['shell_argv']
    assert any(argv[i:i + 3] == ('--ro-bind', str(source), str(source)) for i in range(len(argv)))
    call, = runtime.tool_calls(task)
    saved = runtime.script_input_snapshot(task, call['id'])
    assert saved == {'tool_record_id': call['id'], 'manifest': [], 'content': None,
                     'sha256': None, 'failure': 'script_input_byte_limit'}
    assert not list(state.glob('skill-input-*'))


@pytest.mark.parametrize('explicit_reference', [False, True])
def test_installed_skill_keeps_explicit_material_reference_through_script_authorization(tmp_path, explicit_reference):
    """提示词中的路径不是授权；正式 references 必须进入脚本挂载。"""
    from personal_ai.runtime import RuntimeService
    from personal_ai.skills.library import SkillLibrary

    async def run():
        state = tmp_path / 'state'
        state.mkdir()
        work = tmp_path / 'work'
        work.mkdir()
        source = tmp_path / 'source-skill'
        source.mkdir()
        (source / 'SKILL.md').write_text('# 文件转换\n运行 run.mjs。')
        (source / 'run.mjs').write_text('console.log("fixture")')
        material = tmp_path / 'approved.json'
        material.write_text('{"input": "original"}')
        other = tmp_path / 'not-authorized.json'
        other.write_text('{"private": true}')
        library = SkillLibrary(Store(state / 'tickets.sqlite3'))
        installed = library.install_local(source)
        runtime = RuntimeStore(library.store)
        service = RuntimeService(runtime, lambda: pytest.fail('检查授权不应调用模型'),
            permission_factory=PermissionBroker,
            policy_factory=lambda: PolicyReview(allowed_roots=(work,), writable_roots=(work,)),
            skill_resolver=lambda scope, version: library.trial_document(version),
            skill_resources=library.runtime_resources)
        handle = await service.submit(f'请读取 {material} 并生成草稿', start_paused=True,
            references=[str(material)] if explicit_reference else (),
            skill_scope='installed', skill_version=installed['version'],
            skill_trial={'version': installed['version'], 'digest': installed['digest'], 'criteria': '输入转换'})
        assert await service.authorize(handle.task_id, {'document.read', 'shell.command'},
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5), skill_scripts=True)
        permission = runtime.permission_broker(handle.task_id)
        root = library.runtime_resources(installed['version'])['root']
        policy = PolicyReview(allowed_roots=(work,), writable_roots=(work,), skill_root=root)
        policy.additional_read_paths = tuple(map(Path, permission.read_roots))
        adapter = PiModelAdapter(PiRunner(state, 'fixture', 'fixture', None, session_cwd=work))
        adapter.bind_runtime(task_id=handle.task_id, session_id=handle.session_id, runtime=runtime,
                             policy=policy, permission=permission)
        try:
            shell = adapter._prepare_skill_shell()
            assert (material in shell.read_files) is explicit_reference
            assert other not in shell.read_files
            assert all(not path.is_relative_to(root) for path in shell.read_files)
            assert runtime.model_calls(handle.task_id) == []
        finally:
            await adapter.close()
            await service.shutdown()
    asyncio.run(run())
