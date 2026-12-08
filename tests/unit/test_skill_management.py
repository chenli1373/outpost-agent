import asyncio
import json

import pytest

from personal_ai.persistence.database import Store, StateConflict
from personal_ai.skills.library import SkillLibrary
from personal_ai.skills.management import SkillManagement, MANAGEMENT_TOOL
from personal_ai.runtime.contracts import ToolCall


def test_management_only_executes_frozen_task_request_and_reuses_result(tmp_path):
    library = SkillLibrary(Store(tmp_path / 'state.sqlite3'))
    management = SkillManagement(library)
    source = tmp_path / 'reader'
    source.mkdir()
    (source / 'SKILL.md').write_text('# 原样')
    rules = tmp_path / 'rules.md'
    rules.write_text('核对源码')
    number = management.authorize(1, 'install_local', {
        'directory': str(source), 'personal': True, 'rules_path': str(rules)})
    with pytest.raises(StateConflict, match='当前任务'):
        asyncio.run(management.execute(2, number))
    result = asyncio.run(management.execute(1, number))
    (source / 'SKILL.md').write_text('# Changed')
    assert asyncio.run(management.execute(1, number)) == result
    assert len(library.list()) == 1
    assert result['category'] == 'personal' and result['status'] == 'pending'
    assert library.trial_document(result['version'])['acceptance_rules']['text'] == '核对源码'
    assert management.status(1, number)['status'] == 'succeeded'
    with pytest.raises(StateConflict, match='参数'):
        asyncio.run(management.gateway(1).execute(ToolCall('1', 'skill_manage', {'request_id': number, 'category': 'builtin'}), MANAGEMENT_TOOL))


@pytest.mark.parametrize('operation,arguments', [
    ('seed_product_builtins', {}), ('confirm_trial', {}), ('install_local', {'directory': '/a', 'category': 'builtin'}),
    ('install_local', {'directory': '/a', 'personal': 'true'}), ('install_github', {'repository': 'a/b'}),
])
def test_management_authorization_rejects_unscoped_or_privileged_operations(tmp_path, operation, arguments):
    management = SkillManagement(SkillLibrary(Store(tmp_path / 'state.sqlite3')))
    with pytest.raises(StateConflict):
        management.authorize(1, operation, arguments)


def test_inflight_or_unknown_management_result_is_not_replayed(tmp_path):
    library = SkillLibrary(Store(tmp_path / 'state.sqlite3'))
    management = SkillManagement(library)
    number = management.authorize(1, 'list', {})
    with library.store.session() as db:
        db.execute("UPDATE skill_management_requests SET status='running' WHERE id=?", (number,))
    with pytest.raises(StateConflict, match='不重复执行'):
        asyncio.run(management.execute(1, number))
    assert management.status(1, number)['status'] == 'running'


def test_management_policy_preserves_tool_budget_and_exact_request_scope():
    from personal_ai.policy import PolicyReview
    policy = PolicyReview(skill_management_request_ids=frozenset({'approved'}), max_tool_calls=1)
    assert not policy.review(ToolCall('1', 'skill_manage', {'request_id': 'other'}), MANAGEMENT_TOOL).allowed
    assert policy.review(ToolCall('2', 'skill_manage', {'request_id': 'approved'}), MANAGEMENT_TOOL).allowed
    assert policy.review(ToolCall('3', 'skill_manage', {'request_id': 'approved'}), MANAGEMENT_TOOL).reason == 'tool_budget_exhausted'


def test_cancelled_wait_keeps_actual_operation_result_queryable(tmp_path, monkeypatch):
    from threading import Event
    library = SkillLibrary(Store(tmp_path / 'state.sqlite3'))
    management = SkillManagement(library)
    started, release = Event(), Event()
    calls = []
    def operation():
        calls.append(True)
        started.set()
        assert release.wait(5)
        return {'result': 'completed'}
    monkeypatch.setattr(library, 'list', operation)
    number = management.authorize(1, 'list', {})
    async def run():
        task = asyncio.create_task(management.execute(1, number))
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(StateConflict, match='不重复'):
            await management.execute(1, number)
        release.set()
    asyncio.run(run())  # 等待线程完成，实际结果仍保存。
    assert management.status(1, number)['status'] == 'succeeded'
    assert asyncio.run(management.execute(1, number)) == {'result': 'completed'}
    assert len(calls) == 1


def test_harness_bridge_timeout_does_not_change_default_mcp_timeout():
    from personal_ai.adapters.pi.model import PiModelAdapter
    from personal_ai.capabilities.registry import ToolRegistry
    registry = ToolRegistry((MANAGEMENT_TOOL,))
    adapter = PiModelAdapter(None, registry=registry)
    adapter._active_tools = ('skill_manage',)
    adapter._turn_registry = registry
    adapter._mcp_tools = {'skill_manage': MANAGEMENT_TOOL}
    metadata = json.loads(adapter._bridge_environment(12345)['PERSONAL_AI_MCP_TOOLS'])
    assert metadata[0]['timeout_ms'] == 165000


def test_proposal_is_inert_and_confirmation_is_task_bound_and_immutable(tmp_path):
    management = SkillManagement(SkillLibrary(Store(tmp_path / 'state.sqlite3')))
    arguments = {'directory': '/not/read/until/authorized', 'personal': True}
    number = management.propose(1, 'install_local', arguments)
    assert management.propose(1, 'install_local', dict(reversed(list(arguments.items())))) == number
    assert management.status(1, number)['status'] == 'proposed'
    assert management.library.list() == []
    with pytest.raises(StateConflict):
        asyncio.run(management.execute(1, number))
    with pytest.raises(StateConflict):
        management.authorize(2, 'install_local', arguments, proposal_id=number)
    with pytest.raises(StateConflict):
        management.authorize(1, 'install_local', arguments | {'personal': False}, proposal_id=number)
    assert management.authorize(1, 'install_local', arguments, proposal_id=number) == number
    assert management.authorize(1, 'install_local', arguments, proposal_id=number) == number
    assert management.status(1, number)['status'] == 'authorized'
    assert len(management.requests(1)) == 1


def test_proposal_gateway_does_not_install_and_preserves_read_gateway(tmp_path):
    from personal_ai.skills.management import PROPOSAL_TOOL
    from personal_ai.capabilities.registry import PI_TOOL_BINDINGS
    management = SkillManagement(SkillLibrary(Store(tmp_path / 'state.sqlite3')))
    class Reads:
        async def execute(self, call, binding):
            assert call.name == 'read'
            return ToolResult('ok', 'resource')
    from personal_ai.domain.calls import ToolResult
    gateway = management.gateway(1, Reads())
    result = asyncio.run(gateway.execute(ToolCall('1', 'skill_propose', {
        'operation': 'install_local', 'arguments': {'directory': '/nonexistent'}}), PROPOSAL_TOOL))
    assert json.loads(result.summary)['status'] == 'proposed'
    assert management.library.list() == []
    assert asyncio.run(gateway.execute(ToolCall('2', 'read', {'path': '/resource'}), PI_TOOL_BINDINGS[0])).summary == 'resource'


@pytest.mark.parametrize('status', ['authorized', 'running', 'succeeded', 'failed'])
def test_repeated_proposal_preserves_existing_request_in_every_state(tmp_path, status):
    from personal_ai.skills.management import PROPOSAL_TOOL
    management = SkillManagement(SkillLibrary(Store(tmp_path / 'state.sqlite3')))
    arguments = {'directory': '/original', 'personal': True}
    number = management.authorize(1, 'install_local', arguments)
    with management.library.store.session() as db:
        # 模拟旧版未排序参数，避免迁移前记录绕过去重。
        db.execute('UPDATE skill_management_requests SET status=?,arguments=? WHERE id=?',
                   (status, json.dumps(dict(reversed(list(arguments.items())))), number))
    result = asyncio.run(management.gateway(1).execute(ToolCall('p', 'skill_propose', {
        'operation': 'install_local', 'arguments': arguments}), PROPOSAL_TOOL))
    payload = json.loads(result.summary)
    assert payload['proposal_id'] == number and payload['status'] == status
    assert len(management.requests(1)) == 1
    if status == 'authorized':
        assert management.authorize(1, 'install_local', arguments) == number
    else:
        with pytest.raises(StateConflict, match='不重复授权'):
            management.authorize(1, 'install_local', arguments)
        with pytest.raises(StateConflict, match='不重复授权'):
            management.authorize(1, 'install_local', arguments, proposal_id=number)
    assert management.status(1, number)['status'] == status


def test_concurrent_direct_authorization_reuses_single_request(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    management = SkillManagement(SkillLibrary(Store(tmp_path / 'state.sqlite3')))
    barrier = Barrier(2)
    def authorize():
        barrier.wait(timeout=5)
        return management.authorize(1, 'list', {})
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(authorize), pool.submit(authorize)
        assert first.result(timeout=5) == second.result(timeout=5)
    assert len(management.requests(1)) == 1


def test_new_list_request_can_refresh_after_previous_result(tmp_path):
    management = SkillManagement(SkillLibrary(Store(tmp_path / 'state.sqlite3')))
    previous = management.authorize(1, 'list', {})
    asyncio.run(management.execute(1, previous))
    latest = management.propose(1, 'list', {})
    assert latest != previous
    assert management.status(1, latest)['status'] == 'proposed'
    assert management.authorize(1, 'list', {}, proposal_id=latest) == latest


@pytest.mark.parametrize('operation', ['install_github', 'inspect_github'])
def test_retired_remote_requests_remain_queryable_but_cannot_execute(tmp_path, operation):
    library = SkillLibrary(Store(tmp_path / 'state.sqlite3'))
    management = SkillManagement(library)
    arguments = {'repository': 'owner/repo', 'path': 'skills/reader'}
    with pytest.raises(StateConflict, match='不支持'):
        management.propose(1, operation, arguments)
    with library.store.session() as db:
        db.execute("INSERT INTO skill_management_requests(id,task_id,operation,arguments,status) VALUES (?,1,?,?,'authorized')",
                   ('legacy', operation, json.dumps(arguments)))
    with pytest.raises(StateConflict, match='不支持'):
        asyncio.run(management.execute(1, 'legacy'))
    assert management.status(1, 'legacy')['status'] == 'authorized'
    assert library.list() == []


def test_management_lifecycle_uses_library_guards_and_preserves_history(tmp_path):
    library = SkillLibrary(Store(tmp_path / 'state.sqlite3'))
    management = SkillManagement(library)
    source = tmp_path / 'reader'
    source.mkdir()
    (source / 'SKILL.md').write_text('# 原样')
    item = library.install_local(source)
    def run(operation, arguments):
        number = management.authorize(1, operation, arguments)
        return asyncio.run(management.execute(1, number))
    personal = run('fork_personal', {'version': item['version'], 'alias': 'my-reader'})
    assert personal['category'] == 'personal' and personal['status'] == 'pending'
    assert library.detail(item['version'])['category'] == 'external'
    rules = tmp_path / 'rules.md'
    rules.write_text('必须核对来源')
    frozen = run('attach_acceptance_rules', {'version': personal['version'], 'path': str(rules)})
    assert frozen['acceptance_rules'] is not None
    assert run('bind', {'project_key': 'project', 'version': personal['version']})['changed']
    assert run('bindings', {'project_key': 'project'})[0]['version'] == personal['version']
    assert run('uninstall', {'version': item['version']})['removed']
    assert library.detail(item['version'])['removed_at'] is not None
    assert run('restore', {'version': item['version']})['removed_at'] is None
    assert library.read_file(item['version'], 'SKILL.md')[0] == b'# \xe5\x8e\x9f\xe6\xa0\xb7'
    # 相同变更不能在同任务产生新的执行编号，查询操作仍可刷新。
    with pytest.raises(StateConflict, match='不重复授权'):
        run('uninstall', {'version': item['version']})


def test_management_cannot_remove_builtin_or_self_confirm_trial(tmp_path):
    library = SkillLibrary(Store(tmp_path / 'state.sqlite3'))
    item = library.seed_product_builtins()[0]
    management = SkillManagement(library)
    for operation in ('uninstall', 'restore'):
        number = management.authorize(1, operation, {'version': item['version']})
        with pytest.raises(StateConflict, match='内置'):
            asyncio.run(management.execute(1, number))
        assert management.status(1, number)['status'] == 'failed'
    with pytest.raises(StateConflict):
        management.propose(1, 'confirm_trial', {'version': item['version']})
    assert library.detail(item['version'])['removed_at'] is None


@pytest.mark.parametrize('operation,arguments', [
    ('rollback_binding', {'project_key': 'p', 'version': 'v'}),
    ('fork_personal', {'version': 'v', 'alias': None}),
    ('bind', {'project_key': 'p', 'version': 'v', 'expected_version': 42}),
    ('uninstall', {'version': 'v', 'force': True}),
    ('attach_acceptance_rules', {'version': 'v', 'path': '/rules', 'overwrite': True}),
])
def test_management_lifecycle_rejects_missing_or_privilege_expanding_arguments(tmp_path, operation, arguments):
    management = SkillManagement(SkillLibrary(Store(tmp_path / 'state.sqlite3')))
    with pytest.raises(StateConflict):
        management.propose(1, operation, arguments)
    assert management.requests(1) == []
