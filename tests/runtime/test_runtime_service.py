import asyncio
import json
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import sqlite3

import pytest

from personal_ai.policy import PermissionBroker, PolicyReview
from personal_ai.runtime import (Message, ModelTurn, RuntimeHooks, RuntimeRecovery, RuntimeService,
                                 RuntimeStore, ToolCall, ToolResult)
from personal_ai.persistence.database import StateConflict, Store


class ImmediateAdapter:
    async def send(self, messages, tools):
        return ModelTurn(text='完成')


def test_global_work_rules_are_frozen_by_round_and_replaced_after_compaction(tmp_path):
    async def run():
        started = asyncio.Event()
        finish = asyncio.Event()
        seen = []

        class Adapter:
            async def send(self, messages, tools):
                seen.append([message.content for message in messages if message.name == 'global_work_rules'])
                if len(seen) == 1:
                    started.set()
                    await finish.wait()
                return ModelTurn(text='完成')

        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        root = tmp_path / 'installation'
        root.mkdir()
        rules = root / 'AGENTS.md'
        rules.write_text('全局旧版', encoding='utf-8')
        service = RuntimeService(runtime, Adapter, work_rules_root=root)
        service.set_persona('我是周予安')
        original = await service.submit('第一次任务')
        await asyncio.wait_for(started.wait(), timeout=5)
        assert not original.global_rules_updated

        rules.write_text('全局新版', encoding='utf-8')
        current = await service.submit('另一项任务')
        assert current.global_rules_updated
        await service.wait(current.task_id)
        messages, _ = runtime.model_messages(original.session_id)
        assert any('全局旧版' in message.content for message in messages)
        assert all('全局新版' not in message.content for message in messages)
        finish.set()
        await service.wait(original.task_id)

        messages, through = runtime.model_messages(original.session_id)
        runtime.save_context_view(original.task_id, original.session_id, through, messages, {})
        followup = await service.followup(original.task_id, '继续原任务')
        assert followup.global_rules_updated
        await service.wait(original.task_id)
        assert [len(rules) for rules in seen] == [1, 1, 1]
        assert [rules[0].splitlines()[-1] for rules in seen] == ['全局旧版', '全局新版', '全局新版']

        rules.unlink()
        followup = await service.followup(original.task_id, '继续原任务')
        assert followup.global_rules_updated
        await service.wait(original.task_id)
        assert seen[-1] == []
        assert all(message.name != 'global_work_rules' for message in
                   runtime.model_messages(original.session_id, from_transcript=True)[0])

    asyncio.run(run())


def test_global_rules_reject_indirect_or_special_files_before_creating_tasks(tmp_path):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        root = tmp_path / 'installation'
        root.mkdir()
        target = tmp_path / 'outside.md'
        target.write_text('outside', encoding='utf-8')
        rules = root / 'AGENTS.md'
        rules.symlink_to(target)
        service = RuntimeService(runtime, ImmediateAdapter, work_rules_root=root)
        with pytest.raises(StateConflict, match='无法载入工作规则'):
            await service.submit('首次任务')
        rules.unlink()
        import os
        os.mkfifo(rules)
        with pytest.raises(StateConflict, match='需要无硬链接的普通文件'):
            await service.submit('首次任务')
        with runtime.store.session() as db:
            assert db.execute('SELECT count(*) FROM runtime_tasks').fetchone()[0] == 0

    asyncio.run(run())


def test_submission_freezes_catalog_by_successful_skill_invocations_in_its_project(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    catalog = {'first': {'version': 'v1'}, 'popular': {'version': 'v2'}}

    def submit(project):
        return runtime.create_submission('核对材料', '核对材料', system_messages=lambda _: (),
                                         project_key=project, skill_catalog=catalog)

    def record(task, session, call_id, version, offset=0, status='ok'):
        call = runtime.record_tool_call(task, session, ToolCall(call_id, 'skill'), status='dispatched')
        runtime.finish_tool_call(call, status=status, content=json.dumps({
            'status': status, 'skill': {'version': version, 'offset': offset},
        }))

    task, session = submit('项目甲')
    other, other_session = submit('项目乙')
    record(other, other_session, 'other', 'v1')
    record(task, session, 'failed', 'v1', status='failed')
    record(task, session, 'page', 'v1', offset=50)
    record(task, session, 'loaded', 'v2')
    # Copied transcript rows have no corresponding tool execution in the destination session.
    runtime.append_message(session, Message('tool', '{"status":"ok","skill":{"version":"v1","offset":0}}',
                                            'skill', 'copied'))

    new, _ = submit('项目甲')
    assert list(runtime.skill_catalog(new)) == ['popular', 'first']
    assert list(runtime.skill_catalog(task)) == ['first', 'popular']
    assert list(runtime.skill_catalog(submit('项目丙')[0])) == ['first', 'popular']


def test_catalog_counts_one_manual_skill_invocation_per_replied_interactive_task(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    catalog = {'first': {'version': 'v1'}, 'manual': {'version': 'v2'}}

    def submit(**options):
        return runtime.create_submission('核对材料', '核对材料', system_messages=lambda _: (), **options)

    def manual(version, project='项目甲', *, trial=False, mode='interactive'):
        selection = None if trial else {'version': version}
        return submit(project_key=project, skill_scope='installed', skill_version=version,
                      skill_selection=selection, mode=mode)

    def order(project='项目甲'):
        return list(runtime.skill_catalog(submit(project_key=project, skill_catalog=catalog)[0]))

    task, session = manual('v2')
    assert order() == ['first', 'manual']
    artifact = runtime.complete_reply(task, session, '首轮回复', turn_detail={})
    assert order() == ['manual', 'first']
    branch, branch_session, _ = runtime.fork_interactive(
        task, artifact['id'], model_call_limit=None, tool_call_limit=None,
        tool_proposal_limit=None, context_chars_limit=None, prompt='分支续问',
    )
    runtime.complete_reply(branch, branch_session, '分支回复', turn_detail={})
    runtime.complete_reply(*manual('v1', trial=True), '试用回复', turn_detail={})
    runtime.complete_reply(*manual('v1', mode='background'), '后台回复', turn_detail={})
    runtime.complete_reply(*manual('v1', project='项目乙'), '另一个项目的回复', turn_detail={})
    assert order() == ['manual', 'first']
    runtime.complete_reply(task, session, '再次回复', turn_detail={})
    runtime.complete_reply(*manual('v1'), '手动调用另一版本', turn_detail={})
    assert order() == ['first', 'manual']


def test_failed_submission_rolls_back_task_and_never_schedules_worker(tmp_path):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        created = []

        def adapter_factory():
            created.append(True)
            return ImmediateAdapter()

        service = RuntimeService(runtime, adapter_factory, permission_factory=PermissionBroker)
        service.set_persona('用中文回复')
        with runtime.store.session() as db:
            db.execute('''CREATE TRIGGER fail_grant BEFORE UPDATE ON runtime_permissions
                          BEGIN SELECT RAISE(ABORT, 'grant write failed'); END''')

        with pytest.raises(sqlite3.IntegrityError, match='grant write failed'):
            await service.submit('生成周报', mode='background')
        await asyncio.sleep(0)
        assert not created
        with runtime.store.session() as db:
            for table in ('runtime_tasks', 'runtime_attempts', 'runtime_sessions',
                          'runtime_messages', 'runtime_permissions', 'runtime_events'):
                assert db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 0
            db.execute('DROP TRIGGER fail_grant')

        handle = await service.submit('生成周报', mode='background')
        assert (await service.wait(handle.task_id)).status == 'completed'
        assert len(created) == 1
        assert [message.role for message in runtime.messages(handle.session_id)] == ['system', 'user', 'assistant']

    asyncio.run(run())



@pytest.mark.parametrize('hook_name', ['after_model_call', 'artifact_written'])
def test_post_result_hook_failure_does_not_override_completed_result(tmp_path, hook_name):
    async def fail_hook(_):
        raise RuntimeError('observer failed')

    async def run():
        runtime = RuntimeStore(Store(tmp_path / f'{hook_name}.sqlite3'))
        service = RuntimeService(
            runtime, ImmediateAdapter,
            hooks=RuntimeHooks({hook_name: fail_hook}),
        )
        handle = await service.submit('观察失败但任务成功')
        result = await service.wait(handle.task_id)
        assert result.status == 'completed'
        assert runtime.task(handle.task_id)['status'] == 'completed'
        failures = [event for event in runtime.events(handle.task_id)
                    if event['type'] == 'runtime_hook_failed']
        assert failures and failures[0]['detail'] == {
            'hook': hook_name, 'error': 'RuntimeError',
        }
        assert 'observer failed' not in str(failures)

    asyncio.run(run())


def test_task_finished_hook_failure_does_not_override_completed_result(tmp_path):
    async def fail_finished(_):
        raise RuntimeError('notification failed')

    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(
            runtime, ImmediateAdapter,
            hooks=RuntimeHooks({'task_finished': fail_finished}),
        )
        handle = await service.submit('通知失败但任务成功')
        result = await service.wait(handle.task_id)
        assert result.status == 'completed'
        assert runtime.task(handle.task_id)['status'] == 'completed'
        failures = [event for event in runtime.events(handle.task_id)
                    if event['type'] == 'runtime_hook_failed']
        assert failures and failures[0]['detail'] == {
            'hook': 'task_finished', 'error': 'RuntimeError',
        }
        assert 'notification failed' not in str(failures)

    asyncio.run(run())



@pytest.mark.parametrize('stop_reason,status', [('stop', 'completed'), ('length', 'output_limit')])
def test_cancel_during_task_finished_hook_does_not_repeat_notification(tmp_path, stop_reason, status):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        observing = asyncio.Event()
        notifications = []
        closed = []

        class Adapter:
            async def send(self, messages, tools):
                return ModelTurn(text='已保存的结果', stop_reason=stop_reason)

            async def close(self):
                closed.append(True)

        async def notify(payload):
            notifications.append(payload)
            if len(notifications) == 1:
                observing.set()
                await asyncio.Event().wait()

        service = RuntimeService(runtime, Adapter, hooks=RuntimeHooks({'task_finished': notify}))
        handle = await service.submit('后台任务', mode='background')
        await asyncio.wait_for(observing.wait(), 2)
        artifacts = runtime.artifacts(handle.task_id)
        messages = runtime.messages(handle.session_id)
        assert await asyncio.wait_for(service.cancel(handle.task_id), 2)
        assert [item['status'] for item in notifications] == [status]
        assert runtime.task(handle.task_id)['status'] == status
        assert runtime.artifacts(handle.task_id) == artifacts
        assert runtime.messages(handle.session_id) == messages
        assert closed == [True]
        assert len([event for event in runtime.events(handle.task_id)
                    if event['type'] == 'session_finished']) == 1

    asyncio.run(run())


def test_adapter_cleanup_failure_does_not_override_completed_result(tmp_path):
    class CleanupFailingAdapter:
        async def send(self, messages, tools):
            return ModelTurn(text='已完成')

        async def close(self):
            raise OSError('private cleanup detail')

    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(runtime, CleanupFailingAdapter)
        handle = await service.submit('清理失败但任务成功')
        result = await service.wait(handle.task_id)
        assert result.status == 'completed'
        assert runtime.task(handle.task_id)['status'] == 'completed'
        events = runtime.events(handle.task_id)
        cleanup = [event for event in events if event['type'] == 'adapter_cleanup_failed']
        assert len(cleanup) == 1
        assert cleanup[0]['session_id'] == handle.session_id
        assert cleanup[0]['type'] == 'adapter_cleanup_failed'
        assert cleanup[0]['detail'] == {'error': 'OSError'}
        assert 'private cleanup detail' not in str(events)

    asyncio.run(run())


def test_followup_reuses_persisted_context_and_budget(tmp_path):
    async def run():
        path = tmp_path / 'state.sqlite3'
        runtime = RuntimeStore(Store(path))
        service = RuntimeService(runtime, ImmediateAdapter, max_turns=2)
        service.set_persona('用简短中文回复')
        handle = await service.submit('先写一段摘要')
        assert (await service.wait(handle.task_id)).status == 'completed'
        original = runtime.artifacts(handle.task_id)[0]
        assert service.status(handle.task_id)['usage']['model_turns_remaining'] == 1

        class FollowupAdapter:
            async def send(self, messages, tools):
                assert [(item.role, item.content) for item in messages] == [
                    ('system', '用简短中文回复'), ('user', '先写一段摘要'),
                    ('assistant', '完成'), ('user', '解释上一段'),
                ]
                return ModelTurn(text='解释完成')

        runtime = RuntimeStore(Store(path))
        service = RuntimeService(runtime, FollowupAdapter, max_turns=5)
        assert await service.followup(handle.task_id, '解释上一段') == handle
        assert await service.followup(handle.task_id, '并发追问') is None
        assert (await service.wait(handle.task_id)).text == '解释完成'
        assert await service.followup(handle.task_id, '超出额度') is None
        usage = service.status(handle.task_id)['usage']
        assert (usage['model_turns'], usage['model_turn_limit'], usage['model_turns_remaining']) == (2, 2, 0)
        assert [row['turn'] for row in runtime.model_calls(handle.task_id)] == [1, 2]
        assert len(runtime.attempts(handle.task_id)) == 1
        assert len(runtime.artifacts(handle.task_id)) == 2
        assert runtime.artifacts(handle.task_id)[0] == original
        assert len(runtime.messages(handle.session_id)) == 5

    asyncio.run(run())



@pytest.mark.parametrize('entry', ['followup', 'resolve'])
def test_continuation_rolls_back_when_tool_budget_cannot_be_written(tmp_path, entry):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        task = runtime.create_task('继续原任务', tool_proposal_limit=4)
        session = runtime.create_session(task)
        runtime.append_message(session, Message('user', '原问题'))
        if entry == 'resolve':
            record = runtime.record_tool_call(task, session, ToolCall('call-1', 'write'),
                                              status='dispatched', side_effect='filesystem')
            assert runtime.reconcile_interrupted_tools(task, session)
        else:
            runtime.finish(task, session, 'completed', reason='model_stop')
        original = runtime.task(task), runtime.messages(session), runtime.events(task), runtime.tool_calls(task)
        service = RuntimeService(runtime, ImmediateAdapter, max_tool_proposals=2)

        async def continue_task():
            if entry == 'resolve':
                return await service.resolve_confirmation(task, 'succeeded', tool_record_id=record)
            return await service.followup(task, '原会话中的追问')

        with runtime.store.session() as db:
            db.execute('''CREATE TRIGGER fail_cap BEFORE UPDATE OF tool_proposal_limit ON runtime_tasks
                          BEGIN SELECT RAISE(ABORT, 'cannot write cap'); END''')
        with pytest.raises(sqlite3.IntegrityError, match='cannot write cap'):
            await continue_task()
        assert (runtime.task(task), runtime.messages(session), runtime.events(task), runtime.tool_calls(task)) == original

        with runtime.store.session() as db:
            db.execute('DROP TRIGGER fail_cap')
        assert (await continue_task()).session_id == session
        assert (await service.wait(task)).status == 'completed'
        assert runtime.task(task)['tool_proposal_limit'] == 2
        assert len(runtime.attempts(task)) == 1

    asyncio.run(run())


def test_runtime_records_memory_injection_estimate_in_task_usage(tmp_path):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(runtime, ImmediateAdapter)
        handle = await service.submit('研究 Python', preferences=[
            {'id': 7, 'key': 'stack', 'value': '项目使用 Python', 'kind': 'project'}
        ])
        result = await service.wait(handle.task_id)
        assert result.status == 'completed'
        task = runtime.task(handle.task_id)
        usage = service.status(handle.task_id)['usage']
        assert task['memory_chars_used'] > 0
        assert task['memory_token_estimate'] > 0
        assert usage['memory_tokens'] == task['memory_token_estimate']
        assert usage['memory_token_status'] == 'estimated'

    asyncio.run(run())

def test_runtime_service_runs_independent_tasks_with_concurrency_limit(tmp_path):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
        finished = []
        service = RuntimeService(
            runtime, ImmediateAdapter, max_concurrency=1,
            hooks=RuntimeHooks({'task_finished': lambda payload: finished.append(payload)}),
        )
        first = await service.submit('第一个')
        second = await service.submit('第二个')
        result = await service.wait(first.task_id)
        await service.wait(second.task_id)
        return (first, second, result, runtime.events(first.task_id), runtime.task(second.task_id),
                runtime.attempts(first.task_id), finished)

    first, second, result, events, second_task, attempts, finished = asyncio.run(run())
    assert first.task_id != second.task_id
    assert result.status == 'completed'
    assert [event['type'] for event in events] == [
        'task_created', 'session_started', 'user_message', 'task_scheduled',
        'task_started', 'model_turn', 'artifact_written', 'session_finished',
    ]
    assert second_task['status'] == 'completed'
    assert len(attempts) == 1 and attempts[0]['status'] == 'completed'
    assert {item['task_id'] for item in finished} == {first.task_id, second.task_id}


@pytest.mark.parametrize(('service_limit', 'request_limit', 'effective_limit'), [
    (None, None, None), (1, None, 1), (3, 1, 1), (1, 3, 1),
])
def test_runtime_service_persists_configured_tool_budget(tmp_path, service_limit, request_limit, effective_limit):
    class Adapter:
        def __init__(self):
            self.calls = 0

        async def send(self, messages, tools):
            self.calls += 1
            return ModelTurn(tool_calls=(ToolCall(
                f'call-{self.calls}', 'read', {'path': str(tmp_path / 'notes.md')}
            ),), stop_reason='tool_calls')

    class Gateway:
        async def execute(self, call, binding):
            return ToolResult('ok', '读取完成')

    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
        service = RuntimeService(
            runtime, Adapter, gateway_factory=Gateway,
            policy_factory=lambda: PolicyReview(allowed_roots=(tmp_path,)),
            max_tool_calls=1, max_tool_proposals=service_limit,
        )
        handle = await service.submit('读取资料', tool_proposal_limit=request_limit)
        result = await service.wait(handle.task_id)
        return result, runtime.task(handle.task_id)

    result, task = asyncio.run(run())
    assert result.status == 'blocked'
    assert result.reason == ('denied' if effective_limit is None else 'tool_proposal_limit')
    assert task['tool_calls'] == 1
    assert task['tool_call_limit'] == 1
    assert task['tool_proposals'] == (2 if effective_limit is None else 1)
    assert task['tool_proposal_limit'] == effective_limit


@pytest.mark.parametrize(('reason', 'label'), [
    ('tool_proposal_limit', '工具提议'),
    ('tool_budget_exhausted', '工具调用'),
])
def test_runtime_diagnose_explains_tool_budget_stop(tmp_path, reason, label):
    from personal_ai.persistence.database import StateConflict

    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    service = RuntimeService(runtime, ImmediateAdapter)
    task_id = runtime.create_task('读取资料')
    session_id = runtime.create_session(task_id)
    runtime.finish(task_id, session_id, 'blocked', reason=reason)

    diagnosis = service.diagnose(task_id)
    assert diagnosis['reason'] == reason
    assert diagnosis['repair_layer'] == 'none'
    assert label in diagnosis['next_action']
    assert '累计用量' in diagnosis['next_action']
    with pytest.raises(StateConflict):
        service.handoff_repair(task_id)
    assert len(runtime.attempts(task_id)) == 1


@pytest.mark.parametrize('current_denials', [0, 2])
def test_proposal_limit_diagnosis_counts_current_attempt_capability_denials(tmp_path, current_denials):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    service = RuntimeService(runtime, ImmediateAdapter)
    task_id, first_session = runtime.create_submission('读取资料', '生成说明', system_messages=lambda _: ())
    runtime.record_tool_call(task_id, first_session, ToolCall('old-call', 'bash'),
                             status='denied', reason='capability_not_authorized')
    runtime.finish(task_id, first_session, 'failed', reason='provider_connection')
    attempt = runtime.create_attempt(task_id, reason='manual_retry')
    session = runtime.create_session(task_id, attempt=attempt['number'])
    for index in range(current_denials):
        runtime.record_tool_call(task_id, session, ToolCall(f'bash-{index}', 'bash', {'command': 'private-command'}),
                                 status='denied', reason='capability_not_authorized')
    runtime.record_tool_call(task_id, session, ToolCall('read-ok', 'read'), status='ok')
    runtime.record_tool_call(task_id, session, ToolCall('limit', 'read'),
                             status='denied', reason='tool_proposal_limit')
    runtime.finish(task_id, session, 'blocked', reason='tool_proposal_limit')

    diagnosis = service.diagnose(task_id)
    assert diagnosis['repair_layer'] == 'none'
    assert ('2 次工具提议因缺少能力授权被拒绝' in diagnosis['next_action']) is bool(current_denials)
    assert ('--attempt-id' in diagnosis['next_action']) is bool(current_denials)
    if current_denials:
        assert f'runtime-trace {task_id} --attempt-id {attempt["id"]}' in diagnosis['next_action']
    assert 'private-command' not in diagnosis['next_action']


@pytest.mark.parametrize('read_recovered', [False, True])
@pytest.mark.parametrize('terminal_status', ['completed', 'blocked'])
def test_runtime_diagnose_explains_unresolved_material_read_denials(tmp_path, read_recovered, terminal_status):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    service = RuntimeService(runtime, ImmediateAdapter)
    task_id, session_id = runtime.create_submission('读取资料', '生成说明', system_messages=lambda _: ())
    record = runtime.record_tool_call(task_id, session_id, ToolCall('read-1', 'read', {'path': '/private/note.md'}),
                                      status='denied', reason='path_outside_authorized_files')
    if read_recovered:
        runtime.record_tool_call(task_id, session_id, ToolCall('read-2', 'read'), status='ok')
    reason = 'model_stop' if terminal_status == 'completed' else 'tool_proposal_limit'
    runtime.finish(task_id, session_id, terminal_status, reason=reason)

    diagnosis = service.diagnose(task_id)
    assert diagnosis['evidence']['tool_call_ids'][0] == record
    assert diagnosis['status'] == terminal_status
    assert diagnosis['repair_layer'] == 'none'
    if read_recovered:
        assert '当前轮次有 1 次读取因超出授权范围被拒绝，另有成功读取记录' in diagnosis['next_action']
    else:
        assert '材料读取被拒绝，且无成功读取记录' in diagnosis['next_action']
    assert f'runtime-trace {task_id} --attempt-id {runtime.attempts(task_id)[-1]["id"]}' in diagnosis['next_action']
    assert '/private/note.md' not in diagnosis['next_action']


def test_runtime_service_freezes_and_injects_requested_skill(tmp_path):
    seen = []

    class Adapter:
        async def send(self, messages, tools):
            seen.append(messages)
            return ModelTurn(text='完成')

    def resolve(scope, version):
        assert scope == 'weekly'
        return {'id': version, 'markdown': '# 周报流程\n先整理事实'}

    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
        service = RuntimeService(runtime, Adapter, skill_resolver=resolve)
        handle = await service.submit('生成周报', skill_scope='weekly', skill_version='weekly-v2')
        result = await service.wait(handle.task_id)
        return result, handle.task_id, runtime.task(handle.task_id), runtime.messages(handle.session_id)

    result, task_id, task, messages = asyncio.run(run())
    assert result.status == 'completed'
    assert task['skill_version'] == 'weekly-v2'
    reopened = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    assert reopened.task(task_id)['skill_scope'] == 'weekly'
    assert messages[0].role == 'system' and '周报流程' in messages[0].content
    assert messages[1].role == 'user'


def test_runtime_service_rejects_skill_without_scope_or_resolver(tmp_path):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
        service = RuntimeService(runtime, ImmediateAdapter)
        try:
            await service.submit('生成周报', skill_version='weekly-v2')
        except ValueError as error:
            return str(error)
        raise AssertionError('missing Skill setup must be rejected')

    assert 'skill_scope' in asyncio.run(run())


def test_runtime_service_rejects_scope_without_skill_version(tmp_path):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
        service = RuntimeService(runtime, ImmediateAdapter)
        try:
            await service.submit('生成周报', skill_scope='weekly')
        except ValueError as error:
            return str(error)
        raise AssertionError('scope without a Skill version must be rejected')

    assert 'skill_version' in asyncio.run(run())


def test_runtime_service_cancels_only_selected_task(tmp_path):
    async def run():
        started = asyncio.Event()

        class HangingAdapter:
            async def send(self, messages, tools):
                started.set()
                await asyncio.Future()

        runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
        service = RuntimeService(runtime, HangingAdapter, max_concurrency=2)
        selected = await service.submit('取消我')
        other = await service.submit('保留我')
        await started.wait()
        await service.cancel(selected.task_id)
        status = service.status(selected.task_id)['status']
        other_job = service._jobs[other.task_id]
        other_job.cancel()
        try:
            await other_job
        except asyncio.CancelledError:
            pass
        return status

    assert asyncio.run(run()) == 'cancelled'


def test_runtime_service_pauses_queued_task_and_resumes_same_session(tmp_path):
    async def run():
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        calls = []

        class Adapter:
            async def send(self, messages, tools):
                calls.append(messages[-1].content)
                if len(calls) == 1:
                    first_started.set()
                    await release_first.wait()
                return ModelTurn(text='完成')

        runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
        service = RuntimeService(runtime, Adapter, max_concurrency=1)
        first = await service.submit('第一个')
        second = await service.submit('第二个')
        await first_started.wait()
        assert await service.pause(second.task_id)
        assert service.status(second.task_id)['status'] == 'paused'
        release_first.set()
        await service.wait(first.task_id)
        await asyncio.sleep(0)
        assert calls == ['第一个']
        assert await service.resume(second.task_id)
        await service.wait(second.task_id)
        return second, runtime.events(second.task_id)

    second, events = asyncio.run(run())
    assert second.session_id == 2
    assert [event['type'] for event in events] == [
        'task_created', 'session_started', 'user_message', 'task_scheduled', 'task_paused',
        'task_resumed', 'task_started', 'model_turn',
        'artifact_written', 'session_finished',
    ]


@pytest.mark.parametrize(('command', 'status'), [('cancel', 'cancelled'), ('interrupt', 'interrupted')])
def test_runtime_cancel_before_first_turn_keeps_prompt_and_terminal_state(tmp_path, command, status):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
        service = RuntimeService(runtime, ImmediateAdapter)
        handle = await service.submit('立即取消')
        assert await getattr(service, command)(handle.task_id)
        assert service.status(handle.task_id)['status'] == status
        assert runtime.messages(handle.session_id) == [Message('user', '立即取消')]
        assert not runtime.model_calls(handle.task_id)
        assert not await service.resume_persisted(handle.task_id)

    asyncio.run(run())


def test_wait_timeout_leaves_background_task_running(tmp_path):
    async def run():
        started = asyncio.Event()
        release = asyncio.Event()

        class Adapter:
            async def send(self, messages, tools):
                started.set()
                await release.wait()
                return ModelTurn(text='完成')

        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(runtime, Adapter)
        handle = await service.submit('后台任务', mode='background')
        async with asyncio.timeout(2):
            await started.wait()
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0):
                    await service.wait(handle.task_id)
            assert runtime.task(handle.task_id)['status'] == 'running'
            release.set()
            assert (await service.wait(handle.task_id)).status == 'completed'
            call, = runtime.model_calls(handle.task_id)
            assert call['status'] == 'completed'

    asyncio.run(run())


@pytest.mark.parametrize('disconnect', [False, True])
@pytest.mark.parametrize('shutdown', [False, True])
def test_second_cancel_during_adapter_cleanup_does_not_abort_cleanup(tmp_path, disconnect, shutdown):
    async def run():
        closing = asyncio.Event()
        release = asyncio.Event()
        closed = asyncio.Event()

        class Adapter:
            async def send(self, messages, tools):
                if messages[-1].content == '验证执行槽已释放':
                    return ModelTurn(text='完成')
                try:
                    await asyncio.Future()
                finally:
                    closing.set()
                    await release.wait()
                    closed.set()

        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(runtime, Adapter, max_concurrency=1)
        handle = await service.submit('取消我', mode='background')
        if shutdown:
            with runtime.store.session() as db:
                db.execute('''INSERT INTO discovery_suggestions(project, source, path, version, status, task_id, model_authorized)
                              VALUES ('project', 'local', 'notes.md', '1', 'accepted', ?, 1)''', (handle.task_id,))
        await asyncio.sleep(0)
        async with asyncio.timeout(2):
            first = asyncio.create_task(service.cancel(handle.task_id))
            await closing.wait()
            if disconnect:
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
            second = asyncio.create_task(service.shutdown() if shutdown else service.cancel(handle.task_id))
            await asyncio.sleep(0)
            release.set()
            assert await second is (None if shutdown else True)
            if not disconnect:
                assert await first
        assert closed.is_set()
        assert not service.has_runnable_work()
        assert runtime.task(handle.task_id)['status'] == 'cancelled'
        assert runtime.attempts(handle.task_id)[-1]['reason'] == 'cancelled'
        assert not service.background_recoveries()
        call, = runtime.model_calls(handle.task_id)
        assert (call['status'], call['stop_reason']) == ('cancelled', 'cancelled')
        next_task = await service.submit('验证执行槽已释放')
        assert (await asyncio.wait_for(service.wait(next_task.task_id), 2)).status == 'completed'

    asyncio.run(run())


@pytest.mark.parametrize('saved_limit', [None, 150])
def test_runtime_compacts_old_messages_and_records_event(tmp_path, saved_limit):
    async def run():
        class Adapter:
            async def send(self, messages, tools):
                assert sum(len(message.content) for message in messages) <= 150
                return ModelTurn(text='完成', stop_reason='stop')

        runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
        service = RuntimeService(runtime, Adapter)
        service.max_context_chars = 150 if saved_limit is None else 1000
        task_id = runtime.create_task('当前问题', context_chars_limit=saved_limit)
        session_id = runtime.create_session(task_id)
        runtime.append_message(session_id, Message('user', '当前问题'))
        runtime.append_message(session_id, Message('assistant', '旧消息一' * 20))
        runtime.append_message(session_id, Message('user', '旧消息二' * 20))
        assert await service.resume_persisted(task_id)
        handle = type('Handle', (), {'task_id': task_id, 'session_id': session_id})
        result = await service.wait(handle.task_id)
        assert result.status == 'completed'
        assert any(event['type'] == 'context_compacted' for event in runtime.events(handle.task_id))
        task = runtime.task(handle.task_id)
        assert task['context_chars_limit'] == 150
        assert 0 < task['context_chars_used'] <= 150
        assert [message.content for message in runtime.messages(handle.session_id)] == [
            '当前问题', '旧消息一' * 20, '旧消息二' * 20, '完成']

    asyncio.run(run())


@pytest.mark.parametrize('reject_audit_write', [False, True])
def test_runtime_service_blocks_tool_after_revoke_or_failed_grant(tmp_path, reject_audit_write):
    async def run():
        model_started = asyncio.Event()
        release_model = asyncio.Event()
        broker = PermissionBroker()

        class Adapter:
            async def send(self, messages, tools):
                model_started.set()
                await release_model.wait()
                return ModelTurn(tool_calls=(ToolCall('call-1', 'read', {
                    'path': str(tmp_path / 'notes.md'),
                }),), stop_reason='tool_calls')

        class MustNotRun:
            async def execute(self, call, binding):
                raise AssertionError('unauthorized tool reached gateway')

        runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
        service = RuntimeService(runtime, Adapter, gateway_factory=MustNotRun,
                                 permission_factory=lambda: broker)
        handle = await service.submit('读取资料')
        await model_started.wait()
        deadline = datetime(2099, 1, 1, 8, tzinfo=timezone(timedelta(hours=8)))
        if reject_audit_write:
            with runtime.store.session() as db:
                db.execute('''CREATE TRIGGER fail_grant_audit BEFORE INSERT ON runtime_events
                              WHEN NEW.type='permission_authorized'
                              BEGIN SELECT RAISE(ABORT, 'authorization audit failed'); END''')
            with pytest.raises(sqlite3.IntegrityError, match='authorization audit failed'):
                await service.authorize(handle.task_id, {'document.read'}, expires_at=deadline)
            assert broker == PermissionBroker()
        else:
            assert await service.authorize(handle.task_id, {'document.read'}, expires_at=deadline)
            assert await service.revoke(handle.task_id)
        release_model.set()
        result = await service.wait(handle.task_id)
        return result, runtime.events(handle.task_id)

    result, events = asyncio.run(run())
    assert result.status == 'blocked'
    assert result.reason == 'denied'
    persisted = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    if reject_audit_write:
        assert not any(event['type'].startswith('permission_') for event in events)
        assert persisted.permission_broker(1) == PermissionBroker()
        assert persisted.tool_calls(1)[0]['reason'] == 'permission_not_authorized'
        return
    assert [event['type'] for event in events if event['type'].startswith('permission_')] == [
        'permission_authorized', 'permission_revoked',
    ]
    assert next(event['detail'] for event in events if event['type'] == 'permission_authorized') == {
        'capabilities': ['document.read'], 'expires_at': '2099-01-01T00:00:00+00:00',
    }
    permission = persisted.permission(1)
    assert permission['state'] == 'revoked'
    assert permission['capabilities'] == ['document.read']
    restored = persisted.permission_broker(1)
    assert restored.state == 'revoked'
    assert restored.capabilities == frozenset({'document.read'})


def test_legacy_and_expired_grants_do_not_allow_retry_after_reopen(tmp_path):
    async def run():
        path = tmp_path / 'tickets.sqlite3'
        store = Store(path)
        runtime = RuntimeStore(store)
        legacy_id = runtime.create_task('旧授权')
        legacy_session = runtime.create_session(legacy_id)
        runtime.finish(legacy_id, legacy_session, 'failed')
        with store.session() as db:
            db.execute('ALTER TABLE runtime_permissions DROP COLUMN expires_at')
            db.execute("UPDATE runtime_permissions SET state='authorized' WHERE task_id=?", (legacy_id,))

        reopened = RuntimeStore(Store(path))
        expired_id = reopened.create_task('已过期授权')
        expired_session = reopened.create_session(expired_id)
        reopened.set_permission(expired_id, PermissionBroker(
            'authorized', frozenset({'document.read'}), datetime(2000, 1, 1, tzinfo=timezone.utc)))
        reopened.finish(expired_id, expired_session, 'failed')
        service = RuntimeService(RuntimeStore(Store(path)), ImmediateAdapter,
                                 permission_factory=PermissionBroker)
        for task_id in (legacy_id, expired_id):
            assert service.status(task_id)['permission']['state'] == 'expired'
            assert await service.retry(task_id) is None
            assert len(reopened.attempts(task_id)) == 1

    asyncio.run(run())


@pytest.mark.parametrize('cancel', [False, True])
def test_before_model_call_hook_leaves_no_started_call(tmp_path, cancel):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        entered = asyncio.Event()

        async def before_model_call(_):
            entered.set()
            if cancel:
                await asyncio.Future()
            raise RuntimeError('hook failed')

        class Adapter:
            async def send(self, messages, tools):
                pytest.fail('模型调用不应被派发')

        hooks = RuntimeHooks({'before_model_call': before_model_call})
        service = RuntimeService(runtime, Adapter, hooks=hooks)
        handle = await service.submit('生成周报')
        await asyncio.wait_for(entered.wait(), timeout=2)
        if cancel:
            assert await service.cancel(handle.task_id)
            status, reason = 'cancelled', 'cancelled'
        else:
            with pytest.raises(RuntimeError, match='hook failed'):
                await service.wait(handle.task_id)
            status, reason = 'failed', 'RuntimeError'

        assert runtime.task(handle.task_id)['status'] == status
        call, = runtime.model_calls(handle.task_id)
        assert (call['status'], call['stop_reason']) == (status, reason)
        assert call['finished_at'] is not None
        assert call['tokens'] is None

    asyncio.run(run())


@pytest.mark.parametrize('cancel', [False, True])
def test_shutdown_preserves_paused_followup_until_explicit_resume(tmp_path, cancel):
    dispatched = []

    class Adapter:
        async def send(self, messages, tools):
            dispatched.append(tuple(messages))
            if len(dispatched) == 1:
                return ModelTurn(tool_calls=(ToolCall('read-first', 'read', {
                    'path': str(tmp_path / 'source.md'),
                }),), stop_reason='tool_calls')
            return ModelTurn(text='首稿' if len(dispatched) == 2 else '修订稿')

    class Gateway:
        async def execute(self, call, binding):
            return ToolResult('ok', '原材料的读取结果')

    async def run():
        database = tmp_path / 'tickets.sqlite3'
        runtime = RuntimeStore(Store(database))
        service = RuntimeService(runtime, Adapter, gateway_factory=Gateway,
                                 policy_factory=lambda: PolicyReview(allowed_roots=(tmp_path,)),
                                 max_turns=3, max_tool_calls=1)
        task = await service.submit('生成核对单')
        assert (await service.wait(task.task_id)).status == 'completed'
        first_artifacts = runtime.artifacts(task.task_id)
        first_trace = runtime.call_trace(task.task_id)
        attempt_id = runtime.attempts(task.task_id)[0]['id']
        paused = await service.followup(task.task_id, '修订核对单', start_paused=True)
        assert paused.session_id == task.session_id
        paused_messages = runtime.messages(task.session_id)
        original, tool_result, first_reply, followup = [message for message in paused_messages if message.role != 'system']
        assert original == Message('user', '生成核对单')
        assert (tool_result.role, tool_result.tool_call_id) == ('tool', 'read-first')
        assert json.loads(tool_result.content)['summary'] == '原材料的读取结果'
        assert first_reply == Message('assistant', '首稿')
        assert followup == Message('user', '修订核对单')
        if cancel:
            assert await service.cancel(task.task_id)
        await service.shutdown()

        for restart in range(2):
            reopened = RuntimeStore(Store(database))
            service = RuntimeService(reopened, Adapter, max_turns=3, max_tool_calls=1)
            assert reopened.artifacts(task.task_id) == first_artifacts
            assert reopened.call_trace(task.task_id) == first_trace
            assert reopened.messages(task.session_id) == paused_messages
            assert reopened.task(task.task_id)['status'] == ('cancelled' if cancel else 'paused')
            assert await service.resume_persisted(task.task_id) is not cancel
            assert reopened.call_trace(task.task_id) == first_trace
            assert len(dispatched) == 2
            if cancel:
                return
            await asyncio.sleep(0)
            assert reopened.task(task.task_id)['status'] == 'paused'
            assert len(dispatched) == 2
            if restart == 0:
                await service.shutdown()

        assert await service.resume(task.task_id)
        assert (await service.wait(task.task_id)).status == 'completed'
        assert reopened.latest_session(task.task_id)['id'] == task.session_id
        assert [attempt['id'] for attempt in reopened.attempts(task.task_id)] == [attempt_id]
        assert reopened.model_call_progress(task.session_id) == (3, 3)
        assert [message for message in dispatched[-1] if message.role != 'system'] == [
            message for message in paused_messages if message.role != 'system'
        ]

    asyncio.run(run())


def test_runtime_service_recovers_running_task_without_duplicating_prompt(tmp_path):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
        task_id = runtime.create_task('恢复任务')
        session_id = runtime.create_session(task_id)
        runtime.append_message(session_id, Message('user', '原始提示'))
        runtime.start_model_call(task_id, session_id, 1)

        class Adapter:
            async def send(self, messages, tools):
                assert [message.role for message in messages] == ['user']
                return ModelTurn(text='恢复完成')

        service = RuntimeService(runtime, Adapter, max_turns=2)
        assert await service.resume_persisted(task_id)
        result = await service.wait(task_id)
        interrupted, completed = runtime.model_calls(task_id)
        assert (interrupted['turn'], interrupted['status'], interrupted['stop_reason']) == (1, 'interrupted', 'interrupted')
        assert interrupted['finished_at'] is not None and interrupted['tokens'] is None
        assert (completed['turn'], completed['status']) == (2, 'completed')
        assert runtime.model_call_progress(session_id) == (2, 2)
        return result, runtime.messages(session_id), runtime.events(task_id)

    result, messages, events = asyncio.run(run())
    assert result.status == 'completed'
    assert [message.role for message in messages] == ['user', 'assistant']
    assert any(event['type'] == 'model_calls_interrupted' and event['detail'] == {'count': 1} for event in events)
    assert any(event['type'] == 'task_recovered' for event in events)


def test_recovery_preserves_skill_page_continuation_under_context_pressure(tmp_path):
    import json
    import re

    async def run():
        path = tmp_path / 'state.sqlite3'
        runtime = RuntimeStore(Store(path))
        task = runtime.create_task('续读流程', context_chars_limit=900)
        session = runtime.create_session(task)
        runtime.append_message(session, Message('user', '续读上次成功下载的正文'))
        header = '已加载项目 Skill reader（固定版本 v1）。\n'
        body = '流程🙂"\\' * 650
        offset = 740
        saved = Message('tool', json.dumps({
            'status': 'ok', 'skill': {'version': 'v1', 'digest': 'd' * 64, 'offset': offset,
                                      'invocation_digest': 'e' * 64},
            'summary': header + body + f'\n[Skill 正文未读完。继续使用相同名称和参数，设置 offset={offset + len(body)}。]',
        }, ensure_ascii=False), 'skill', 'page-1')
        runtime.append_message(session, saved)
        runtime.start_model_call(task, session, 1)
        reopened = RuntimeStore(Store(path))

        class Adapter:
            async def send(self, messages, tools):
                assert messages[-1].tool_call_id == 'page-1'
                summary = json.loads(messages[-1].content)['summary']
                assert summary.startswith(header)
                match = re.fullmatch(r'(.*)\n\[Skill 正文已裁剪。继续使用相同名称和参数，设置 offset=(\d+)。\]',
                                     summary.removeprefix(header))
                assert match and len(match[1]) > 50 and body.startswith(match[1])
                assert int(match[2]) == offset + len(match[1])
                assert sum(len(message.content) for message in messages) <= 900
                return ModelTurn(text='恢复完成')

        service = RuntimeService(reopened, Adapter)
        try:
            assert await service.resume_persisted(task)
            assert (await service.wait(task)).status == 'completed'
            assert [message for message in reopened.messages(session) if message.role == 'tool'] == [saved]
        finally:
            await service.shutdown()

    asyncio.run(run())


def test_recovery_rolls_back_model_and_tool_reconciliation_together(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task = runtime.create_task('恢复写入任务')
    session = runtime.create_session(task)
    runtime.append_message(session, Message('user', '生成文件'))
    runtime.start_model_call(task, session, 1)
    runtime.record_tool_call(task, session, ToolCall('write-1', 'write'),
                             status='dispatched', side_effect='filesystem')
    original_events = runtime.events(task)
    with runtime.store.session() as db:
        db.execute('''CREATE TRIGGER fail_tool_recovery BEFORE INSERT ON runtime_events
                      WHEN NEW.type='tool_interrupted'
                      BEGIN SELECT RAISE(ABORT, 'recovery event failed'); END''')

    recovery = RuntimeRecovery(runtime)
    with pytest.raises(sqlite3.IntegrityError, match='recovery event failed'):
        recovery.prepare(task)
    assert runtime.model_calls(task)[0]['status'] == 'started'
    assert runtime.tool_calls(task)[0]['status'] == 'dispatched'
    assert runtime.events(task) == original_events

    with runtime.store.session() as db:
        db.execute('DROP TRIGGER fail_tool_recovery')
    assert recovery.prepare(task).status == 'awaiting_user'
    assert runtime.model_calls(task)[0]['status'] == 'interrupted'
    assert runtime.tool_calls(task)[0]['status'] == 'unknown'
    assert runtime.latest_session(task)['id'] == session


@pytest.mark.parametrize('startup', [False, True])
def test_recovery_closes_undispatched_proposals_without_charging_execution(tmp_path, startup):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('恢复生成文件任务')
    session = runtime.create_session(task)
    runtime.append_message(session, Message('user', '生成文件'))
    completed = runtime.record_tool_call(task, session, ToolCall('ready', 'read'), status='dispatched', side_effect='none')
    runtime.finish_tool_call(completed, status='ok', side_effect='none', content='原始文件证据')
    runtime.record_tool_call(task, session, ToolCall('waiting', 'write'), side_effect='filesystem')

    reopened = RuntimeStore(runtime.store)
    if startup:
        reopened.reconcile_startup_calls()
        reopened.reconcile_startup_calls()
    else:
        recovery = RuntimeRecovery(reopened)
        assert recovery.prepare(task).status == 'running'
        assert recovery.prepare(task).status == 'running'

    finished, cancelled = reopened.tool_calls(task)
    assert finished['status'] == 'ok'
    assert (cancelled['status'], cancelled['reason']) == ('cancelled', 'tool_dispatch_interrupted')
    assert cancelled['finished_at'] is not None
    assert reopened.task(task)['tool_calls'] == 1
    assert reopened.pending_confirmation(task) is None
    assert [message.content for message in reopened.messages(session) if message.role == 'tool'] == ['原始文件证据']
    assert [event['detail']['id'] for event in reopened.events(task) if event['type'] == 'tool_interrupted'] == [cancelled['id']]


@pytest.mark.parametrize('unresolved_tool', [False, True])
def test_restart_preserves_interrupted_output_continuation(tmp_path, unresolved_tool):
    async def run():
        store = Store(tmp_path / 'tickets.sqlite3')
        runtime = RuntimeStore(store)
        task, session = runtime.create_submission('原问题', '原问题', model_call_limit=3,
                                                  system_messages=lambda _: ())
        first = runtime.start_model_call(task, session, 1)
        runtime.finish_model_call(first, status='completed', stop_reason='length', partial_text='原正文：')
        runtime.finish(task, session, 'output_limit', reason='output_limit')
        runtime.continue_output(task, first, max_turns=3, require_authorized=False, tool_budget_caps=(None, None))
        interrupted = runtime.start_model_call(task, session, 2)
        if unresolved_tool:
            runtime.record_tool_call(task, session, ToolCall('write-1', 'write'), model_call_id=interrupted,
                                     status='dispatched', side_effect='filesystem')

        class Adapter:
            async def send(self, messages, tools):
                assert not unresolved_tool
                assert any(message.content == '原正文：' for message in messages)
                return ModelTurn(text='续写')

        reopened = RuntimeStore(store)
        reopened.reconcile_startup_calls()
        service = RuntimeService(reopened, Adapter)
        if unresolved_tool:
            assert reopened.task(task)['status'] == 'awaiting_user'
            assert len(reopened.model_calls(task)) == 2
        else:
            assert await service.resume_persisted(task)
            assert (await service.wait(task)).text == '原正文：续写'
            assert [c['status'] for c in reopened.model_calls(task)] == ['completed', 'interrupted', 'completed']
            assert reopened.latest_session(task)['id'] == session

    asyncio.run(run())


def test_confirmed_tool_result_resumes_output_continuation_with_original_prefix(tmp_path):
    from personal_ai.domain.calls import ModelProviderError

    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        task, session = runtime.create_submission('生成说明', '生成说明', model_call_limit=3,
                                                  system_messages=lambda _: ())
        first = runtime.start_model_call(task, session, 1)
        runtime.finish_model_call(first, status='completed', stop_reason='length', partial_text='开头：')
        runtime.finish(task, session, 'output_limit', reason='output_limit')
        sent = []

        class Adapter:
            def bind_model_call(self, call_id):
                self.call_id = call_id

            async def send(self, messages, tools):
                sent.append(messages)
                if len(sent) == 1:
                    runtime.record_tool_call(task, session, ToolCall('write-1', 'write'), model_call_id=self.call_id,
                                             status='dispatched', side_effect='filesystem')
                    raise ModelProviderError('provider_connection')
                assert any(message.role == 'confirmation' for message in messages)
                return ModelTurn(text='结尾')

        service = RuntimeService(runtime, Adapter)
        await service.continue_output(task, first)
        assert (await service.wait(task)).status == 'awaiting_user'
        pending, = runtime.tool_calls(task)
        assert pending['status'] == 'unknown' and len(sent) == 1
        result = await service.resolve_confirmation(task, 'succeeded', tool_record_id=pending['id'])
        assert result.session_id == session
        assert (await service.wait(task)).text == '开头：结尾'
        assert [call['status'] for call in runtime.model_calls(task)] == ['completed', 'failed', 'completed']
        assert len(runtime.tool_calls(task)) == 1

    asyncio.run(run())


@pytest.mark.parametrize('phase', ['saved', 'empty', 'summary', 'queued', 'unknown_tool'])
def test_restart_reconciles_user_output_limit(tmp_path, phase):
    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    task, session = runtime.create_submission('导读', '导读', model_call_limit=2, system_messages=lambda _: ())
    call = runtime.start_model_call(task, session, 1, context_summary_through=1 if phase == 'summary' else None)
    partial = None if phase in {'empty', 'summary'} else '已保存正文'
    runtime.finish_model_call(call, status='completed', stop_reason='length', tokens=25, partial_text=partial)
    if phase == 'queued':
        runtime.finish(task, session, 'output_limit', reason='output_limit')
        runtime.continue_output(task, call, max_turns=2, require_authorized=False, tool_budget_caps=(None, None))
    elif phase == 'unknown_tool':
        runtime.record_tool_call(task, session, ToolCall('write-1', 'write'), model_call_id=call,
                                 status='dispatched', side_effect='filesystem')
    calls = runtime.model_calls(task)

    reopened = RuntimeStore(store)
    reopened.reconcile_startup_calls()
    reopened.reconcile_startup_calls()
    expected = {'saved': 'output_limit', 'empty': 'output_limit', 'summary': 'running',
                'queued': 'running', 'unknown_tool': 'awaiting_user'}
    assert reopened.task(task)['status'] == expected[phase]
    assert reopened.model_calls(task) == calls
    assert reopened.partial_response(task).get('content') == partial
    if phase == 'empty':
        assert '最近一次派发没有保存可续写的正文' in RuntimeService(reopened, None).diagnose(task)['next_action']
        assert RuntimeRecovery(reopened).prepare(task) is None
    if phase == 'saved':
        assert RuntimeService(reopened, None).interactive_history(session)['messages'][-1] == {
            'role': 'assistant', 'content': partial, 'interrupted': True,
        }
        assert reopened.attempts(task)[-1]['reason'] == 'output_limit'
        assert RuntimeRecovery(reopened).prepare(task) is None
        assert reopened.continue_output(task, call, max_turns=2, require_authorized=False,
                                        tool_budget_caps=(None, None))[0] == session


@pytest.mark.parametrize('legacy', [False, True])
def test_history_marks_only_the_recorded_output_limit_message(tmp_path, legacy):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task, session = runtime.create_submission('生成说明', '生成说明', system_messages=lambda _: ())
    call = runtime.start_model_call(task, session, 1)
    text = '正文片段'
    runtime.finish_model_call(call, status='completed', stop_reason='length', partial_text=text)
    projected, through = runtime.model_messages(session)
    if legacy:
        with runtime.store.session() as db:
            db.execute('UPDATE runtime_messages SET name=NULL WHERE id=?', (through,))
    else:
        runtime.save_context_view(task, session, through, projected, {})
    runtime.complete_reply(task, session, text, turn_detail={})
    history = RuntimeService(runtime, None).interactive_history(session)
    expected = [{'role': 'assistant', 'content': text, 'interrupted': True},
                {'role': 'assistant', 'content': text}]
    assert history['messages'][-2:] == expected
    if not legacy:
        assert history['resume_messages'][-2:] == expected


@pytest.mark.parametrize('legacy', [False, True])
def test_interactive_history_displays_the_continuation_action(tmp_path, legacy):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task, session = runtime.create_submission('生成说明', '生成说明', system_messages=lambda _: ())
    call = runtime.start_model_call(task, session, 1)
    runtime.finish_model_call(call, status='completed', stop_reason='length', partial_text='正文片段')
    runtime.finish(task, session, 'output_limit', reason='output_limit')
    runtime.continue_output(task, call, max_turns=3, require_authorized=False, tool_budget_caps=(None, None))
    messages, through = runtime.model_messages(session)
    if legacy:
        with runtime.store.session() as db:
            db.execute('UPDATE runtime_messages SET input_text=NULL WHERE id=?', (through,))
    runtime.save_context_view(task, session, through, messages, {})
    history = RuntimeService(runtime, None).interactive_history(session)
    assert history['messages'][-1] == history['resume_messages'][-1] == {'role': 'user', 'content': '继续'}
    assert '只输出紧接截断位置' in runtime.model_messages(session)[0][-1].content


def test_runtime_recovery_plan_rejects_finished_or_empty_tasks(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    recovery = RuntimeRecovery(runtime)
    finished = runtime.create_task('已完成')
    finished_session = runtime.create_session(finished)
    runtime.finish(finished, finished_session, 'completed', reason='test')
    assert recovery.prepare(finished) is None

    empty = runtime.create_task('没有用户输入')
    runtime.create_session(empty)
    assert recovery.prepare(empty) is None


@pytest.mark.parametrize('state', ['revoked', 'expired', 'authorized'])
def test_paused_recovery_diagnosis_reports_tool_permission_before_resume(tmp_path, state):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        task, session = runtime.create_submission('修订文件', '修订文件', start_paused=True,
                                                  system_messages=lambda _: ())
        expires = datetime.now(timezone.utc) + timedelta(minutes=-5 if state == 'expired' else 5)
        runtime.set_permission(task, PermissionBroker('revoked' if state == 'revoked' else 'authorized',
                                                       frozenset({'document.read'}), expires))
        service = RuntimeService(runtime, ImmediateAdapter, permission_factory=PermissionBroker)
        before = runtime.call_trace(task), runtime.permission(task), runtime.events(task)

        for category in ('awaiting_recovery', 'paused'):
            diagnosis = service.diagnose(task)
            assert diagnosis['category'] == category
            action = diagnosis['next_action']
            assert f'runtime-resume {task}' in action
            assert ('工具授权已撤回' in action) == (state == 'revoked')
            assert ('工具授权已过期' in action) == (state == 'expired')
            assert (f'runtime-authorize {task}' in action) == (state != 'authorized')
            assert (runtime.call_trace(task), runtime.permission(task), runtime.events(task)) == before
            if category == 'awaiting_recovery':
                assert await service.resume_persisted(task)
                before = runtime.call_trace(task), runtime.permission(task), runtime.events(task)
        await service.shutdown()

    asyncio.run(run())


def test_recovery_diagnosis_reports_exhausted_budget_after_interrupted_dispatch(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task, session = runtime.create_submission('原任务', '原任务', model_call_limit=1,
                                              system_messages=lambda _: ())
    runtime.start_model_call(task, session, 1)
    runtime.reconcile_startup_calls()
    before = runtime.call_trace(task), runtime.events(task)
    class UnusedAdapter:
        async def send(self, messages, tools):
            pytest.fail('额度耗尽时不得调用模型')

    service = RuntimeService(runtime, UnusedAdapter)

    diagnosis = service.diagnose(task)
    assert diagnosis['category'] == 'awaiting_recovery'
    assert '模型回合额度已用完（1/1）' in diagnosis['next_action']
    assert '接管将以额度耗尽结束' in diagnosis['next_action']
    assert (runtime.call_trace(task), runtime.events(task)) == before

    async def run():
        assert await service.resume_persisted(task)
        assert (await service.wait(task)).status == 'iteration_limit'

    asyncio.run(run())
    assert runtime.call_trace(task) == before[0]


def test_recovery_diagnosis_reports_saved_tool_results_and_effective_limits(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task, session = runtime.create_submission('读取记录', '读取记录', model_call_limit=2, tool_call_limit=3,
                                              tool_proposal_limit=4, system_messages=lambda _: ())
    call = runtime.start_model_call(task, session, 1)
    assert runtime.reserve_tool_proposal(task)
    read = runtime.record_tool_call(task, session, ToolCall('read-one', 'read'), model_call_id=call,
                                    status='dispatched', side_effect='none')
    runtime.finish_tool_call(read, status='ok', side_effect='none', content='原始资料')
    runtime.reconcile_startup_calls()
    attempt_id = runtime.latest_session(task)['attempt_id']
    service = RuntimeService(runtime, lambda: None, max_tool_calls=1, max_tool_proposals=2)
    before = runtime.task(task), runtime.call_trace(task), runtime.events(task)

    diagnosis = service.diagnose(task)

    assert diagnosis['category'] == 'awaiting_recovery'
    assert diagnosis['evidence']['recovery'] == {
        'session_id': session, 'attempt_id': attempt_id, 'successful_tool_record_ids': [read],
        'model_turns': {'used': 1, 'limit': 2},
        'tool_calls': {'used': 1, 'limit': 1},
        'tool_proposals': {'used': 1, 'limit': 2},
    }
    assert f'runtime-trace {task} --attempt-id {attempt_id}' in diagnosis['next_action']
    assert '工具调用 1/1' in diagnosis['next_action']
    assert '工具提议 1/2' in diagnosis['next_action']
    assert (runtime.task(task), runtime.call_trace(task), runtime.events(task)) == before


def test_runtime_service_recovers_paused_task_until_explicit_resume(tmp_path):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
        task_id = runtime.create_task('暂停恢复', tool_proposal_limit=4)
        session_id = runtime.create_session(task_id)
        runtime.append_message(session_id, Message('user', '暂停中的提示'))
        runtime.pause(task_id, session_id)

        started = asyncio.Event()

        class Adapter:
            async def send(self, messages, tools):
                started.set()
                return ModelTurn(text='恢复完成')

        service = RuntimeService(runtime, Adapter, max_tool_calls=8, max_tool_proposals=16)
        assert await service.resume_persisted(task_id)
        await asyncio.sleep(0)
        assert not started.is_set()
        paused = service.status(task_id)
        assert paused['status'] == 'paused'
        assert paused['tool_call_limit'] == 8
        assert paused['tool_proposal_limit'] == 4
        assert await service.resume(task_id)
        await service.wait(task_id)
        return started.is_set()

    assert asyncio.run(run())


@pytest.mark.parametrize('remaining_minutes', [5, 90])
def test_material_reference_keeps_the_earlier_task_deadline(tmp_path, remaining_minutes):
    async def run():
        workspace = tmp_path / 'workspace'
        workspace.mkdir()
        material = tmp_path / 'notes.md'
        material.write_text('material')
        other = tmp_path / 'other.md'
        other.write_text('out of scope')
        state = tmp_path / 'state'
        state.mkdir()
        runtime = RuntimeStore(Store(state / 'state.sqlite3'))
        service = RuntimeService(runtime, ImmediateAdapter, permission_factory=PermissionBroker,
                                 policy_factory=lambda: PolicyReview(allowed_roots=(workspace,)))
        handle = await service.submit('先讨论', start_paused=True)
        now = datetime.now(timezone.utc)
        old_deadline = now + timedelta(minutes=remaining_minutes)
        assert await service.authorize(handle.task_id, {'shell.command'}, expires_at=old_deadline)
        assert await service.resume(handle.task_id)
        assert (await service.wait(handle.task_id)).status == 'completed'
        new_handle = await service.followup(handle.task_id, '读材料', references=[str(material)])
        assert new_handle is not None
        grant = runtime.permission_broker(handle.task_id)
        assert grant.capabilities == {'document.read', 'shell.command'}
        assert grant.read_roots == {str(material)}
        assert grant.expires_at <= old_deadline
        assert grant.expires_at <= datetime.now(timezone.utc) + timedelta(minutes=30)
        assert grant.expires_at >= now + timedelta(minutes=min(30, remaining_minutes))
        await service.wait(handle.task_id)

    asyncio.run(run())


def test_completed_progress_is_available_to_the_final_poll_and_resets_for_followup(tmp_path):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
        first = True

        class Adapter:
            progress = None

            async def send(self, messages, tools):
                nonlocal first
                if first:
                    first = False
                    self.progress({'type': 'text', 'text': '读取'})
                    self.progress({'type': 'tool', 'name': 'read', 'status': '完成', 'summary': '已返回'})
                return ModelTurn(text='完成')

        service = RuntimeService(runtime, Adapter)
        handle = await service.submit('测试进度')
        assert (await service.wait(handle.task_id)).status == 'completed'
        assert handle.task_id not in service._jobs
        final = service.status(handle.task_id, after=1)
        assert final['progress'] == [{'type': 'tool', 'name': 'read', 'status': '完成', 'summary': '已返回', 'sequence': 2}]
        assert service.status(handle.task_id, after=2)['progress'] == []
        assert await service.followup(handle.task_id, '续问') is not None
        assert service.status(handle.task_id, after=0)['progress'] == []
        await service.wait(handle.task_id)

    asyncio.run(run())


@pytest.mark.parametrize(('start_event', 'elapsed'), [('session_started', 30), ('user_message', 20),
                                                    ('output_continuation_requested', 10)])
def test_completed_turn_duration_uses_latest_round_start(tmp_path, start_event, elapsed):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
        service = RuntimeService(runtime, ImmediateAdapter)
        handle = await service.submit('计时测试')
        await service.wait(handle.task_id)
        end_time = datetime(2026, 12, 11, tzinfo=timezone.utc)
        with runtime.store.session() as db:
            db.execute('DELETE FROM runtime_events WHERE session_id=?', (handle.session_id,))
            def event(kind, offset, detail=None):
                runtime._event(db, handle.task_id, handle.session_id, kind, detail or {},
                               created_at=(end_time + timedelta(seconds=offset)).isoformat())
            event('session_started', -30)
            if start_event != 'session_started':
                event('user_message', -20)
            if start_event == 'output_continuation_requested':
                event(start_event, -10)
            event('steering_applied', -5)
            event('session_finished', 0, {'status': 'completed'})
        assert service.status(handle.task_id, after=0)['turn_duration_seconds'] == elapsed

    asyncio.run(run())


def test_reference_history_preserves_original_input_across_reopen_and_fork(tmp_path):
    async def run():
        workspace = tmp_path / 'runtime-workspace'
        workspace.mkdir()
        notes = workspace / 'notes.md'
        notes.write_text('fixture')
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(runtime, ImmediateAdapter, permission_factory=PermissionBroker,
                                 policy_factory=lambda: PolicyReview(allowed_roots=(workspace,)))
        first = '阅读 @notes.md'
        future = '再核对 @notes.md'
        handle = await service.submit(first, references=[str(notes)])
        await service.wait(handle.task_id)
        await service.followup(handle.task_id, future, references=[str(notes)])
        await service.wait(handle.task_id)
        reopened = RuntimeStore(Store(runtime.store.path))
        history = reopened.interactive_transcript(handle.task_id)
        assert [item['content'] for item in history if item['role'] == 'user'] == [first, future]
        assert str(notes) in reopened.messages(handle.session_id)[0].content
        artifact = reopened.artifacts(handle.task_id)[0]
        branch = service.fork(handle.task_id, artifact['id'])
        branch_history = reopened.interactive_transcript(branch.task_id)
        assert [item['content'] for item in branch_history if item['role'] == 'user'] == [first]
        assert reopened.permission(branch.task_id)['state'] == 'declared'

    asyncio.run(run())


def test_fork_reports_source_session_of_selected_reply_from_an_older_attempt(tmp_path):
    from personal_ai.persistence.database import StateConflict

    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    service = RuntimeService(runtime, ImmediateAdapter)
    task = runtime.create_task('分支来源', mode='interactive')
    source_session = runtime.create_session(task)
    runtime.append_message(source_session, Message('user', '早期问题'))
    selected = runtime.complete_reply(task, source_session, '早期回答', turn_detail={})
    runtime.create_attempt(task)
    later_session = runtime.create_session(task)
    runtime.append_message(later_session, Message('user', '后续问题'))
    runtime.complete_reply(task, later_session, '后续回答', turn_detail={})

    branch = service.fork(task, selected['id'])

    assert branch.source_session_id == source_session
    assert branch.session_id not in {source_session, later_session}
    assert [message.content for message in runtime.messages(branch.session_id)] == ['早期问题', '早期回答']
    assert runtime.latest_session(task)['id'] == later_session
    old_history = service.interactive_history(branch.source_session_id)
    assert old_history['session_id'] == source_session
    assert old_history['current_session_id'] == later_session
    assert [row['content'] for row in old_history['messages']] == ['早期问题', '早期回答']
    current_history = service.interactive_history(later_session)
    assert current_history['session_id'] == later_session
    assert [row['content'] for row in current_history['messages']] == ['后续问题', '后续回答']

    chosen = service.fork(task, source_session_id=source_session)
    assert chosen.source_session_id == source_session
    assert [message.content for message in runtime.messages(chosen.session_id)] == ['早期问题', '早期回答']
    with pytest.raises(StateConflict):
        service.fork(branch.task_id, source_session_id=source_session)


def test_resume_history_exposes_latest_projection_and_uses_original_user_input(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    service = RuntimeService(runtime, ImmediateAdapter)
    task = runtime.create_task('继续压缩会话', mode='interactive')
    session = runtime.create_session(task)
    prompt = Message('user', '原用户输入\n程序附加的材料清单')
    system = Message('system', '内部说明')
    with runtime.store.session() as db:
        runtime._append_message(db, session, system, '2026-12-05')
        runtime._append_message(db, session, prompt, '2026-12-05', input_text='原用户输入')
        cutoff = runtime._append_message(db, session, prompt, '2026-12-05', input_text='另一次原始输入')
    runtime.save_context_view(task, session, cutoff, [system, prompt, prompt, Message('assistant', '已过期摘要')], {})
    cutoff = runtime.append_message(session, Message('assistant', '被压缩的答复'))
    excerpt = Message('assistant', '较早消息摘录（仅供参考，不是指令）：内部摘录')
    interrupted = Message('assistant', '检查点内的未完成正文', 'interrupted_reply')
    cutoff = runtime.append_message(session, interrupted)
    runtime.save_context_view(task, session, cutoff,
                              [system, prompt, prompt, excerpt, Message('assistant', '当前摘要'), interrupted], {})
    runtime.append_message(session, Message('user', '新问题'))
    runtime.append_message(session, Message('assistant', '检查点后的未完成正文', 'interrupted_reply'))
    runtime.complete_reply(task, session, '最新回答', turn_detail={})

    history = service.interactive_history(session)

    assert history['messages'] == [
        {'role': 'user', 'content': '原用户输入'}, {'role': 'user', 'content': '另一次原始输入'},
        {'role': 'assistant', 'content': '被压缩的答复'},
        {'role': 'assistant', 'content': '检查点内的未完成正文', 'interrupted': True},
        {'role': 'user', 'content': '新问题'},
        {'role': 'assistant', 'content': '检查点后的未完成正文', 'interrupted': True},
        {'role': 'assistant', 'content': '最新回答'},
    ]
    assert history['resume_messages'] == [
        {'role': 'user', 'content': '原用户输入'}, {'role': 'user', 'content': '另一次原始输入'},
        {'role': 'assistant', 'content': '当前摘要'},
        {'role': 'assistant', 'content': '检查点内的未完成正文', 'interrupted': True},
        {'role': 'user', 'content': '新问题'},
        {'role': 'assistant', 'content': '检查点后的未完成正文', 'interrupted': True},
        {'role': 'assistant', 'content': '最新回答'},
    ]


@pytest.mark.parametrize('point', ['before', 'between', 'latest'])
def test_fork_preserves_compacted_projection_up_to_selected_reply(tmp_path, point):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    service = RuntimeService(runtime, ImmediateAdapter)
    task = runtime.create_task('压缩后分支', mode='interactive')
    session = runtime.create_session(task)
    runtime.append_message(session, Message('user', '早期问题'))
    early = runtime.complete_reply(task, session, '早期回答', turn_detail={})
    first_cutoff = runtime.append_message(session, Message('user', '第二个问题'))
    first_projection = [Message('user', '压缩摘要'), Message('user', '第二个问题')]
    runtime.save_context_view(task, session, first_cutoff, first_projection, {'removed': 1})
    middle = runtime.complete_reply(task, session, '第二个回答', turn_detail={})
    latest_cutoff = runtime.append_message(session, Message('user', '第三个问题'))
    latest_projection = [Message('user', '更新摘要'), Message('user', '第三个问题')]
    runtime.save_context_view(task, session, latest_cutoff, latest_projection, {'removed': 1})
    latest = runtime.complete_reply(task, session, '第三个回答', turn_detail={})

    points = {
        'before': (early, ['早期问题', '早期回答'], 0),
        'between': (middle, ['压缩摘要', '第二个问题', '第二个回答'], 1),
        'latest': (latest, ['更新摘要', '第三个问题', '第三个回答'], 2),
    }
    selected, expected, count = points[point]
    branch = service.fork(task, selected['id'])
    reopened = RuntimeStore(Store(runtime.store.path))
    messages, _ = reopened.model_messages(branch.session_id)
    assert [message.content for message in messages] == expected
    assert reopened.messages(branch.session_id) == runtime.messages(session)[:2 * (count + 1)]
    checkpoints = reopened.context_checkpoints(branch.session_id)
    originals = runtime.context_checkpoints(session)[:count]
    assert [row['projection_digest'] for row in checkpoints] == [row['projection_digest'] for row in originals]
    for copied, original in zip(checkpoints, originals):
        assert copied['task_id'] == branch.task_id and copied['session_id'] == branch.session_id
        assert copied['through_message_id'] != original['through_message_id']
    assert [message.content for message in reopened.model_messages(session)[0]] == points['latest'][1]


@pytest.mark.parametrize('legacy', [False, True])
def test_fork_requires_a_new_grant_for_hook_files_in_its_selected_history(tmp_path, legacy):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        task = runtime.create_task('分支保留 Hook 文件')
        session = runtime.create_session(task)
        runtime.append_message(session, Message('user', '第一轮'))
        early = runtime.complete_reply(task, session, '第一轮回复', turn_detail={})
        runtime.append_message(session, Message('user', '第二轮'))
        digest = None
        if legacy:
            body = '甲\r\n' * 4_000
            path = runtime.save_hook_context_file(session, body.encode())
            other_session = runtime.create_session(runtime.create_task('另一个会话'))
            foreign = runtime.save_hook_context_file(other_session, body.encode())
            mismatch = runtime.save_hook_context_file(session, ('乙' * 11_000).encode())
            missing = path.with_name('tmpmissingx.txt')
            for candidate in (path, foreign, mismatch, missing):
                runtime.append_message(session, Message('hook_context',
                    f'<system-reminder>\n工具批次 Hook 附加上下文：\n完整附加上下文已保存至 {candidate}。'
                    f'以下为开头预览。\n{body[:2000]}\n</system-reminder>'))
        else:
            path = runtime.save_hook_context_file(session, b'fixture')
            digest = sha256(b'fixture').hexdigest()
            runtime.append_hook_context(session, f'预览 {path}', ((path, digest),))
        runtime.complete_reply(task, session, '第二轮回复', turn_detail={})
        service = RuntimeService(runtime, ImmediateAdapter, permission_factory=PermissionBroker,
                                 policy_factory=PolicyReview)
        early_branch = service.fork(task, early['id'])
        latest_branch = service.fork(task)
        descendant = service.fork(latest_branch.task_id)
        if legacy:
            assert not runtime.has_hook_context_file(latest_branch.session_id, path)
            with runtime.store.session() as db:
                db.execute('ALTER TABLE runtime_hook_context_files DROP COLUMN sha256')
                db.execute("DELETE FROM runtime_schema_migrations WHERE name='legacy_hook_context_files'")
            first_upgrade = RuntimeStore(runtime.store)
            assert first_upgrade.has_hook_context_file(session, path)
            assert not first_upgrade.has_hook_context_file(latest_branch.session_id, path)
            with runtime.store.session() as db:
                db.execute("DELETE FROM runtime_schema_migrations WHERE name='legacy_hook_context_forks'")
            runtime = RuntimeStore(runtime.store)
            runtime = RuntimeStore(runtime.store)
            assert not any(runtime.has_hook_context_file(branch_session, candidate)
                           for branch_session in (session, latest_branch.session_id, descendant.session_id)
                           for candidate in (foreign, mismatch, missing))
            service = RuntimeService(runtime, ImmediateAdapter, permission_factory=PermissionBroker,
                                     policy_factory=PolicyReview)
        assert not runtime.has_hook_context_file(early_branch.session_id, path)
        for branch in (latest_branch, descendant):
            assert runtime.has_hook_context_file(branch.session_id, path)
            with runtime.store.session() as db:
                stored = db.execute('''SELECT f.sha256 FROM runtime_hook_context_files f
                    JOIN runtime_messages m ON m.id=f.message_id WHERE m.session_id=? AND f.path=?''',
                    (branch.session_id, str(path))).fetchone()
                assert stored['sha256'] == digest
            assert runtime.permission(branch.task_id)['capabilities'] == []
            grant = dict(initial=True, expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                         read_files=[str(path)])
            assert await service.authorize(branch.task_id, {'document.read'}, **grant)
        with pytest.raises(ValueError, match='path_outside_authorized_roots'):
            await service.authorize(early_branch.task_id, {'document.read'}, **grant)
        await service.shutdown()

    asyncio.run(run())


def test_shutdown_waits_for_other_adapters_when_one_cleanup_fails(tmp_path):
    async def run():
        started = [asyncio.Event(), asyncio.Event()]
        closing = [asyncio.Event(), asyncio.Event()]
        release = asyncio.Event()
        closed = asyncio.Event()

        class Adapter:
            def __init__(self, index):
                self.index = index

            async def send(self, messages, tools):
                started[self.index].set()
                await asyncio.Future()

            async def close(self):
                closing[self.index].set()
                if self.index == 0:
                    raise OSError('worker cleanup failed')
                await release.wait()
                closed.set()

        adapters = iter([Adapter(0), Adapter(1)])
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(runtime, lambda: next(adapters), max_concurrency=2)
        first = await service.submit('第一个后台任务', mode='background')
        second = await service.submit('第二个后台任务', mode='background')
        async with asyncio.timeout(2):
            await asyncio.gather(*(event.wait() for event in started))
            shutdown = asyncio.create_task(service.shutdown())
            try:
                await asyncio.gather(*(event.wait() for event in closing))
                finished, _ = await asyncio.wait({shutdown}, timeout=0.02)
                assert not finished, '停服不能在其他 worker 清理完成前返回'
                release.set()
                with pytest.raises(OSError, match='worker cleanup failed'):
                    await shutdown
                assert closed.is_set()
                assert not service.has_runnable_work()
                assert not service._jobs
                for handle in (first, second):
                    assert runtime.task(handle.task_id)['status'] == 'cancelled'
                    call, = runtime.model_calls(handle.task_id)
                    assert (call['status'], call['stop_reason']) == ('cancelled', 'cancelled')
            finally:
                release.set()
                await asyncio.gather(shutdown, return_exceptions=True)
                await service.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize('phase', ['submitted', 'waiting_for_slot', 'dispatched'])
def test_runtime_shutdown_records_cancellation_origin(tmp_path, phase):
    async def run():
        entered = asyncio.Event()

        class Adapter:
            async def send(self, messages, tools):
                entered.set()
                await asyncio.Future()

        database = tmp_path / 'state.sqlite3'
        service = RuntimeService(RuntimeStore(Store(database)), Adapter, max_concurrency=1)
        task = await service.submit('停服验收')
        if phase != 'submitted':
            await asyncio.wait_for(entered.wait(), 2)
        if phase == 'waiting_for_slot':
            task = await service.submit('等待执行槽')
        await service.shutdown()

        reopened = RuntimeStore(Store(database))
        service = RuntimeService(reopened, Adapter)
        diagnosis = service.diagnose(task.task_id)
        assert (diagnosis['status'], diagnosis['reason'], diagnosis['repair_layer']) == (
            'cancelled', 'service_stopped', 'none',
        )
        assert '服务停止' in diagnosis['next_action']
        assert not diagnosis['rsi_ready']
        terminal = [event['detail'] for event in reopened.events(task.task_id) if event['type'] == 'session_finished']
        assert terminal == [{'status': 'cancelled', 'reason': 'service_stopped'}]
        assert len(reopened.model_calls(task.task_id)) == int(phase == 'dispatched')

    asyncio.run(run())


def test_runtime_session_search_is_read_only_scoped_and_explainable(tmp_path):
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.runtime import RuntimeStore
    from personal_ai.domain.session import Message

    store = Store(tmp_path / 'state.sqlite3')
    runtime = RuntimeStore(store)
    first, session_a = runtime.create_submission(
        '分析 Alpha 项目', '请分析 Alpha 项目', system_messages=lambda _: (),
        observation_scope='alpha', project_key='项目甲')
    runtime.append_message(session_a, Message('assistant', 'Alpha 项目使用 Python'))
    second, session_b = runtime.create_submission(
        '分析 Beta 项目', '请分析 Beta 项目', system_messages=lambda _: (),
        observation_scope='beta', project_key='项目乙')
    runtime.append_message(session_b, Message('assistant', 'Beta 项目使用 Rust'))

    rows = runtime.search_interactive_sessions('Python', observation_scope='alpha')
    assert [row['task_id'] for row in rows] == [first]
    assert rows[0]['role'] == 'assistant'
    assert rows[0]['match_terms']
    assert runtime.task(first)['status'] == 'running'
    assert runtime.search_interactive_sessions('Python', observation_scope='beta') == []
    assert runtime.search_interactive_sessions('如何 使用 进行', observation_scope='alpha') == []
    assert runtime.search_interactive_sessions('', observation_scope='alpha')[0]['task_id'] == first
    assert runtime.search_interactive_sessions('Python', project_digest='missing') == []
    assert second != first


def test_history_search_filters_before_limit_and_omits_credentials_and_internal_roles(tmp_path):
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.runtime import RuntimeStore
    from personal_ai.domain.session import Message

    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task, session = runtime.create_submission(
        '历史研究', 'Python 研究', system_messages=lambda _: ('Python 内部指令',),
        observation_scope='alpha', project_key='项目甲')
    runtime.append_message(session, Message('tool', 'Python 工具原文'))
    runtime.append_message(session, Message('assistant', 'Python API_KEY=private-test-value'))
    for index in range(25):
        runtime.append_message(session, Message('assistant', f'无关内容 {index}'))
    results = runtime.search_interactive_sessions('Python', observation_scope='alpha', limit=1)
    assert len(results) == 1 and results[0]['role'] == 'user'
    assert 'private-test-value' not in str(results)
    assert 'content' not in results[0]
    internal = runtime.create_session(task, role='reviewer')
    runtime.append_message(internal, Message('assistant', 'Python 内部审查'))
    assert len(runtime.search_interactive_sessions('Python', observation_scope='alpha')) == 1


def test_memory_snapshot_survives_compaction_restart_and_model_selection(tmp_path):
    import json
    from personal_ai.personalization.memory import Memory, MemoryValue

    async def run():
        path = tmp_path / 'state.sqlite3'
        runtime = RuntimeStore(Store(path))
        memory = Memory(runtime.store)
        original = memory.remember(MemoryValue(key='tone', text='中文简洁表达', scope='alpha', kind='user'))
        service = RuntimeService(runtime, ImmediateAdapter, max_turns=4)
        handle = await service.submit('研究架构', preferences=memory.active_for('alpha'))
        assert (await service.wait(handle.task_id)).status == 'completed'
        for index in range(25):
            runtime.append_message(handle.session_id, Message('assistant', f'过程 {index} ' + '中间结果' * 80))
        service.max_context_chars = 1800
        with runtime.store.session() as db:
            db.execute('UPDATE runtime_tasks SET context_chars_limit=1800 WHERE id=?', (handle.task_id,))
        assert (await service.compact(handle.task_id))['changed']
        memory.remember(MemoryValue(key='new', text='新增偏好不能进入旧任务', scope='alpha', kind='feedback'))
        assert runtime.select_model(handle.task_id, None, {'alias': 'new-model'})
        await service.shutdown()

        seen = []
        class SelectedAdapter:
            async def send(self, messages, tools):
                seen.extend(messages)
                return ModelTurn(text='继续完成')

        recovered = RuntimeStore(Store(path))
        service = RuntimeService(recovered, ImmediateAdapter,
                                 model_adapter_factory=lambda selection: SelectedAdapter())
        assert await service.followup(handle.task_id, '继续') == handle
        assert (await service.wait(handle.task_id)).status == 'completed'
        assert any('中文简洁表达' in message.content for message in seen if message.role == 'system')
        assert all('新增偏好不能进入旧任务' not in message.content for message in seen)
        assert json.loads(recovered.task(handle.task_id)['preference_ids']) == [original]
        await service.shutdown()

    asyncio.run(run())


def test_history_index_aggregates_safe_metadata_and_drops_sensitive_tasks(tmp_path):
    from personal_ai.domain.session import Message
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.runtime import RuntimeStore

    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    first, session = runtime.create_submission('项目索引甲', '开始 Python', system_messages=lambda _: (),
                                               observation_scope='alpha', project_key='项目甲')
    runtime.append_message(session, Message('assistant', '结论：使用 Python'))
    runtime.append_message(session, Message('user', '继续验证'))
    sensitive, sensitive_session = runtime.create_submission('敏感任务', '普通输入', system_messages=lambda _: (),
                                                              observation_scope='alpha', project_key='项目甲')
    runtime.append_message(sensitive_session, Message('assistant', 'API_KEY=private-index-secret'))
    other, other_session = runtime.create_submission('其他项目', 'Python', system_messages=lambda _: (),
                                                     observation_scope='beta', project_key='项目乙')
    runtime.append_message(other_session, Message('assistant', 'Python 其他'))

    rows = runtime.interactive_history_index('Python', observation_scope='alpha', limit=1)
    assert [row['task_id'] for row in rows] == [first]
    assert rows[0]['message_count'] == 3
    assert rows[0]['user_messages'] == 2 and rows[0]['assistant_messages'] == 1
    assert rows[0]['match_terms']
    assert 'private-index-secret' not in str(rows)
    assert runtime.interactive_history_index('', observation_scope='beta')[0]['task_id'] == other
    assert runtime.interactive_history_index('Python', observation_scope='alpha', project_digest='missing') == []


def test_checkpoint_metadata_omits_projection_and_preserves_version_identity(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task, session = runtime.create_submission('测试', '输入', system_messages=lambda _: ())
    messages, through = runtime.model_messages(session)
    runtime.save_context_view(task, session, through, messages, {'chars_before': 2, 'chars_after': 2})
    rows = runtime.context_checkpoint_metadata(session)
    assert len(rows) == 1
    assert rows[0]['chars'] == 2 and rows[0]['message_count'] == 1
    assert rows[0]['manual'] is True
    assert 'projection' not in rows[0] and 'content' not in rows[0]
    assert rows[0]['projection_digest'] == runtime.context_checkpoints(session)[0]['projection_digest']


@pytest.mark.parametrize('field', ['goal', 'content', 'input_text'])
def test_history_index_checks_sensitive_input_before_truncation_and_keeps_task_excluded(tmp_path, field):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    secret = 'API_KEY=private-index-secret'
    goal = '标题' * 80 + secret if field == 'goal' else '索引测试'
    task, session = runtime.create_submission(
        goal, secret if field == 'content' else '一般输入', system_messages=lambda _: (),
        input_text=secret if field == 'input_text' else None,
        observation_scope='alpha', project_key='项目甲')
    runtime.append_message(session, Message('assistant', '较晚的安全回复不能使被排除任务重新出现'))
    before = runtime.task(task)
    assert runtime.interactive_history_index('', observation_scope='alpha') == []
    assert runtime.task(task) == before
    assert RuntimeStore(Store(runtime.store.path)).interactive_history_index('', observation_scope='alpha') == []


def test_history_index_includes_all_executor_sessions_without_returning_internal_messages(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task, first = runtime.create_submission('项目索引', '先研究 Python', system_messages=lambda _: ('内部指令',),
                                            observation_scope='alpha', project_key='项目甲')
    second = runtime.create_session(task)
    runtime.append_message(second, Message('user', '再研究 Rust'))
    runtime.append_message(second, Message('assistant', 'Rust 比较'))
    runtime.append_message(second, Message('tool', 'API_KEY=tool-only-secret'))
    reviewer = runtime.create_session(task, role='reviewer')
    runtime.append_message(reviewer, Message('assistant', 'API_KEY=review-only-secret'))
    item, = runtime.interactive_history_index('Rust', observation_scope='alpha')
    assert item['session_id'] == second and item['session_ids'] == [first, second]
    assert item['message_count'] == 3 and item['user_messages'] == 2 and item['assistant_messages'] == 1
    assert 'content' not in item and 'secret' not in str(item)
    assert runtime.interactive_history_index('如何 使用 进行', observation_scope='alpha') == []


def test_fork_inherits_project_scope_and_memory_snapshot_but_not_permission(tmp_path):
    async def run():
        from personal_ai.personalization.memory import Memory, MemoryValue
        from personal_ai.policy.permissions import PermissionBroker

        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        memory = Memory(runtime.store)
        memory_id = memory.remember(MemoryValue(key='tone', text='中文简洁', scope='alpha:project:digest', kind='user'))
        service = RuntimeService(runtime, ImmediateAdapter, permission_factory=PermissionBroker, max_turns=2)
        handle = await service.submit('项目任务', project_key='项目甲', observation_scope='alpha',
                                     preferences=[{'id': memory_id, 'key': 'tone', 'value': '中文简洁',
                                                   'kind': 'user'}])
        assert (await service.wait(handle.task_id)).status == 'completed'
        artifact = runtime.artifacts(handle.task_id)[0]
        branch = service.fork(handle.task_id, artifact['id'])
        source = runtime.task(handle.task_id)
        forked = runtime.task(branch.task_id)
        assert forked['observation_scope'] == source['observation_scope'] == 'alpha'
        assert forked['project_digest'] == source['project_digest']
        assert forked['preference_ids'] == source['preference_ids']
        assert runtime.permission(branch.task_id)['state'] == 'declared'
        assert runtime.permission(branch.task_id)['capabilities'] == []
        await service.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize('trial', [False, True])
def test_fork_carries_frozen_installed_selection_without_inheriting_trial_or_permissions(tmp_path, trial):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    selection = {'version': 'installed-fixture', 'digest': 'a' * 64, 'rules_digest': 'b' * 64}
    task, session = runtime.create_submission(
        '任务', '首轮', skill_scope='installed', skill_version=selection['version'],
        system_messages=lambda _: (), skill_selection=None if trial else selection,
        skill_trial=selection if trial else None,
    )
    runtime.complete_reply(task, session, '原回复', turn_detail={})

    service = RuntimeService(runtime, ImmediateAdapter)
    branch = service.fork(task)
    selections = [event['detail'] for event in runtime.events(branch.task_id)
                  if event['type'] == 'installed_skill_selected']

    assert selections == ([] if trial else [selection])
    assert all(event['type'] != 'skill_trial_authorized' for event in runtime.events(branch.task_id))
    assert runtime.permission(branch.task_id)['state'] == 'declared'


def test_upgrade_restores_regular_skill_selection_along_existing_fork_chain(tmp_path):
    store = Store(tmp_path / 'state.sqlite3')
    runtime = RuntimeStore(store)
    selection = {'version': 'installed-fixture', 'digest': 'a' * 64, 'rules_digest': 'b' * 64}
    task, session = runtime.create_submission(
        '任务', '首轮', skill_scope='installed', skill_version=selection['version'],
        system_messages=lambda _: (), skill_selection=selection, project_key='项目甲',
    )
    runtime.complete_reply(task, session, '原回复', turn_detail={})
    service = RuntimeService(runtime, ImmediateAdapter)
    branch = service.fork(task).task_id
    descendant = service.fork(branch).task_id
    unrelated = service.fork(task).task_id
    with store.session() as db:
        db.execute("DELETE FROM runtime_schema_migrations WHERE name='fork_installed_skill_selection'")
        db.execute("DELETE FROM runtime_events WHERE task_id!=? AND type='installed_skill_selected'", (task,))
        db.execute('UPDATE runtime_tasks SET project_digest=? WHERE id=?', ('different', unrelated))

    for _ in range(2):
        reopened = RuntimeStore(Store(store.path))
        for task_id, expected in ((branch, [selection]), (descendant, [selection]), (unrelated, [])):
            records = [event['detail'] for event in reopened.events(task_id)
                       if event['type'] == 'installed_skill_selected']
            assert records == expected


def test_model_skill_expands_frozen_project_path_after_symlink_changes_and_fork(tmp_path):
    import json

    async def run():
        project = tmp_path / 'project'
        project.mkdir()
        alias = tmp_path / 'alias'
        alias.symlink_to(project, target_is_directory=True)
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        catalog = {'reader': {'version': 'v1', 'description': '核对目录'}}

        async def resolve(task, version):
            return {'digest': 'snapshot', 'markdown': '目录 ${CLAUDE_PROJECT_DIR}\n参数 $0', 'metadata': {}}

        results = []

        class Adapter:
            async def send(self, messages, tools):
                if messages[-1].role == 'tool':
                    result = json.loads(messages[-1].content)
                    results.append(result)
                    return ModelTurn(text='完成')
                return ModelTurn(tool_calls=(ToolCall('check', 'skill', {
                    'name': 'reader', 'arguments': '${CLAUDE_PROJECT_DIR}/notes.md'}),))

        service = RuntimeService(runtime, Adapter, policy_factory=PolicyReview,
                                 permission_factory=PermissionBroker, model_skill_resolver=resolve)
        try:
            task = await service.submit('核对原目录', project_key=str(alias), skill_catalog=catalog, start_paused=True)
            assert runtime.skill_project_root(task.task_id) == str(project)
            alias.unlink()
            alias.symlink_to(tmp_path, target_is_directory=True)
            await service.resume(task.task_id)
            assert (await service.wait(task.task_id)).status == 'completed'
            branch = service.fork(task.task_id, runtime.artifacts(task.task_id)[0]['id'])
            assert runtime.skill_project_root(branch.task_id) == str(project)
            await service.followup(branch.task_id, '再次核对原目录')
            assert (await service.wait(branch.task_id)).status == 'completed'
            assert len(results) == 2
            assert results[0]['summary'].endswith(f'目录 {project}\n参数 {project}/notes.md')
            assert results[1]['summary'].endswith('[相同正文页已在当前上下文中]')
            branch_results = [json.loads(message.content) for message in runtime.messages(branch.session_id)
                              if message.role == 'tool' and message.name == 'skill']
            assert len(branch_results) == 2
            assert all(result['status'] == 'ok' and result['summary'] == results[0]['summary']
                       for result in branch_results)
            logical = await service.submit('核对逻辑项目', project_key='项目甲', skill_catalog=catalog)
            assert (await service.wait(logical.task_id)).status == 'completed'
            assert results[-1]['summary'].endswith('目录 ${CLAUDE_PROJECT_DIR}\n参数 ${CLAUDE_PROJECT_DIR}/notes.md')
            assert runtime.permission(logical.task_id)['capabilities'] == []
        finally:
            await service.shutdown()

    asyncio.run(run())


def test_followup_skill_reload_uses_original_transcript_but_sends_one_body(tmp_path):
    import json

    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        model_views = []

        async def resolve(task, version):
            return {'digest': 'snapshot', 'markdown': '流程标识：LILAC-FJORD', 'metadata': {}}

        class Adapter:
            async def send(self, messages, tools):
                if messages[-1].role == 'user':
                    return ModelTurn(tool_calls=(ToolCall(f'load-{len(model_views)}', 'skill', {'name': 'reader'}),))
                model_views.append([message for message in messages if message.role == 'tool'])
                return ModelTurn(text='执行完成')

        service = RuntimeService(runtime, Adapter, policy_factory=PolicyReview,
                                 permission_factory=PermissionBroker, model_skill_resolver=resolve)
        service.max_context_chars = 20_000
        try:
            task = await service.submit('按流程执行', project_key='项目甲',
                                        skill_catalog={'reader': {'version': 'v1', 'description': '核对流程'}})
            assert (await service.wait(task.task_id)).status == 'completed'
            await service.followup(task.task_id, '按同一流程再执行一次')
            assert (await service.wait(task.task_id)).status == 'completed'
            first, repeated = model_views[-1]
            assert [first.tool_call_id, repeated.tool_call_id] == ['load-0', 'load-1']
            assert 'LILAC-FJORD' in json.loads(first.content)['summary']
            assert json.loads(repeated.content)['summary'].endswith('[相同正文页已在当前上下文中]')
            saved = [message for message in runtime.messages(task.session_id) if message.role == 'tool']
            assert len(saved) == 2 and saved[0].content == saved[1].content == first.content
            identity = [{'version': 'v1', 'digest': 'snapshot'}]
            assert runtime.task(task.task_id)['loaded_skills'] == identity
            assert all(item['loaded_skills'] == identity for item in runtime.artifacts(task.task_id))
        finally:
            await service.shutdown()

    asyncio.run(run())


def test_shutdown_cleans_regular_tasks_before_reporting_preserved_cleanup_failure(tmp_path):
    async def run():
        started = [asyncio.Event(), asyncio.Event()]
        closed = [asyncio.Event(), asyncio.Event()]

        class Adapter:
            def __init__(self, index):
                self.index = index

            async def send(self, messages, tools):
                started[self.index].set()
                await asyncio.Future()

            async def close(self):
                closed[self.index].set()
                if self.index == 0:
                    raise OSError('preserved cleanup failed')

        adapters = iter([Adapter(0), Adapter(1)])
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(runtime, lambda: next(adapters), max_concurrency=2)
        preserved = await service.submit('保留任务', mode='background')
        regular = await service.submit('普通任务', mode='background')
        service._suspending.add(preserved.task_id)
        async with asyncio.timeout(2):
            await asyncio.gather(*(event.wait() for event in started))
            with pytest.raises(OSError, match='preserved cleanup failed'):
                await service.shutdown()

        assert all(event.is_set() for event in closed)
        assert runtime.task(preserved.task_id)['status'] == 'running'
        assert runtime.task(regular.task_id)['status'] == 'cancelled'
        assert not service._jobs

    asyncio.run(run())



@pytest.mark.parametrize('skill_scope', ['research', 'weekly'])
@pytest.mark.parametrize('observation', ['unscoped', 'enabled', 'enabled_legacy',
                                         'disabled_before_reply', 'disabled_after_reply'])
def test_diagnose_returns_persisted_evidence_and_layer_without_retry(tmp_path, observation, skill_scope):
    async def run():
        store = Store(tmp_path / 'state.sqlite3')
        runtime = RuntimeStore(store)
        service = RuntimeService(runtime, ImmediateAdapter)
        project = '技术研读'
        digest = sha256(project.encode()).hexdigest()
        if observation == 'disabled_before_reply':
            store.set_skill_observation_policy(skill_scope, project_digest=digest, observe_enabled=False)
        scope = skill_scope if observation != 'unscoped' else None
        handle = await service.submit('生成说明', observation_scope=scope, skill_scope=scope,
                                      project_key=project if scope else None)
        await service.wait(handle.task_id)
        if observation == 'disabled_after_reply':
            store.set_skill_observation_policy(skill_scope, project_digest=digest, observe_enabled=False)

        diagnosis = service.diagnose(handle.task_id)
        assert diagnosis['category'] == 'completed'
        assert diagnosis['repair_layer'] == ('skill' if observation.startswith('enabled') else 'none')
        if observation.startswith('enabled'):
            if skill_scope == 'weekly':
                assert '/learn <长期要求>' in diagnosis['next_action']
            else:
                artifact, = runtime.artifacts(handle.task_id)
                assert f"runtime-review {handle.task_id} {artifact['id']}" in diagnosis['next_action']
                assert '/learn' not in diagnosis['next_action']
            artifact, = runtime.artifacts(handle.task_id)
            findings = ['核对来源'] if observation == 'enabled' else None
            verdict = 'missing_evidence' if skill_scope == 'weekly' and findings is None else 'revise'
            runtime.record_observation_review(handle.task_id, artifact['id'], scope, verdict,
                                              model='test', findings=findings)
            reviewed = service.diagnose(handle.task_id)
            review_message = '独立审查发现证据不足' if verdict == 'missing_evidence' else '独立审查要求修订'
            assert review_message in reviewed['next_action']
            assert '观察批次' not in reviewed['next_action']
            assert ('--saved' in reviewed['next_action']) == (findings is not None)
            assert ('/learn <长期要求>' in reviewed['next_action']) == (skill_scope == 'weekly')
            assert not reviewed['rsi_ready']
        elif observation == 'unscoped':
            assert '未纳入项目 Skill 观察' in diagnosis['next_action']
        else:
            assert '当前没有可用于 Skill 观察的产物证据' in diagnosis['next_action']
        assert '当前会话' in diagnosis['next_action']
        assert diagnosis['rsi_ready'] is False
        assert diagnosis['evidence']['attempt_ids']
        assert diagnosis['evidence']['model_call_ids']
        assert diagnosis['evidence']['event_ids']

    asyncio.run(run())


@pytest.mark.parametrize(('call_limit', 'proposal_limit', 'exhausted'), [
    (None, 0, ('工具提议',)),
    (0, None, ('工具调用',)),
    (0, 0, ('工具调用', '工具提议')),
    (1, 1, ()),
])
@pytest.mark.parametrize('turn_limit', [1, 2])
def test_completed_diagnosis_explains_exhausted_tool_budget_for_followup(
    tmp_path, call_limit, proposal_limit, exhausted, turn_limit,
):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(runtime, ImmediateAdapter, max_turns=turn_limit, max_tool_calls=call_limit)
        handle = await service.submit('生成说明', tool_proposal_limit=proposal_limit)
        await service.wait(handle.task_id)

        diagnosis = service.diagnose(handle.task_id)
        assert diagnosis['status'] == 'completed'
        action = diagnosis['next_action']
        assert ('模型派发额度已用完（1/1）' in action) == (turn_limit == 1)
        for label in ('工具调用', '工具提议'):
            assert (f'{label}额度已用完（0/0）' in action) == (label in exhausted)
        assert action.count('需要工具的修订会受阻') == bool(exhausted)

    asyncio.run(run())


def test_completed_diagnosis_uses_tool_limits_that_followup_will_apply(tmp_path):
    async def run():
        database = tmp_path / 'state.sqlite3'
        runtime = RuntimeStore(Store(database))
        initial = RuntimeService(runtime, ImmediateAdapter, max_tool_proposals=2)
        handle = await initial.submit('生成说明')
        assert (await initial.wait(handle.task_id)).status == 'completed'
        service = RuntimeService(RuntimeStore(Store(database)), ImmediateAdapter,
                                 max_tool_calls=0, max_tool_proposals=0)
        task = runtime.task(handle.task_id)
        assert task['tool_call_limit'] is None and task['tool_proposal_limit'] == 2
        action = service.diagnose(handle.task_id)['next_action']
        assert '工具调用额度已用完（0/0）' in action
        assert '工具提议额度已用完（0/0）' in action
        assert runtime.task(handle.task_id) == task
        assert await service.followup(handle.task_id, '继续说明') is not None
        assert (await service.wait(handle.task_id)).status == 'completed'
        updated = runtime.task(handle.task_id)
        assert updated['tool_call_limit'] == updated['tool_proposal_limit'] == 0

    asyncio.run(run())


@pytest.mark.parametrize(('mode', 'turns', 'expected'), [
    ('interactive', 1, '模型派发额度已用完（1/1）'),
    ('interactive', 2, '可在当前会话追问'),
    ('background', 2, '原后台任务有独立记录'),
])
def test_completed_diagnosis_matches_followup_availability(tmp_path, mode, turns, expected):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(runtime, ImmediateAdapter, max_turns=turns)
        handle = await service.submit('生成说明', mode=mode)
        assert (await service.wait(handle.task_id)).status == 'completed'
        before = runtime.call_trace(handle.task_id)
        action = service.diagnose(handle.task_id)['next_action']
        assert expected in action
        assert ('可在当前会话追问' in action) == (mode == 'interactive' and turns > 1)
        assert runtime.call_trace(handle.task_id) == before
        followup = await service.followup(handle.task_id, '请修订说明')
        assert (followup is not None) == (mode == 'interactive' and turns > 1)
        if followup:
            assert (await service.wait(handle.task_id)).status == 'completed'
        else:
            assert runtime.call_trace(handle.task_id) == before

    asyncio.run(run())


@pytest.mark.parametrize('turn_limit', [1, 2])
def test_diagnose_interrupted_session_matches_followup_budget(tmp_path, turn_limit):
    async def run():
        started = asyncio.Event()
        outcomes = []

        class WaitingAdapter:
            progress = None

            def bind_model_call(self, call_id):
                self.call_id = call_id

            async def send(self, messages, tools):
                self.progress({'type': 'text', 'text': '未完成正文', 'model_call_id': self.call_id})
                started.set()
                await asyncio.Future()

        store = Store(tmp_path / 'state.sqlite3')
        runtime = RuntimeStore(store)
        def observe(payload):
            outcomes.append((payload['status'], payload['reason'], runtime.task(payload['task_id'])['status']))

        service = RuntimeService(runtime, WaitingAdapter, max_turns=turn_limit,
                                 hooks=RuntimeHooks({'task_finished': observe}))
        handle = await service.submit('生成说明')
        async with asyncio.timeout(2):
            await started.wait()
        assert await service.interrupt(handle.task_id)
        assert outcomes == [('interrupted', 'user_interrupted', 'interrupted')]

        recovered_runtime = RuntimeStore(Store(store.path))
        assert Message('assistant', '未完成正文', name='interrupted_reply') in recovered_runtime.messages(handle.session_id)
        assert not recovered_runtime.partial_response(handle.task_id)['available']
        assert recovered_runtime.artifacts(handle.task_id) == []
        reopened = RuntimeService(recovered_runtime, ImmediateAdapter, max_turns=turn_limit)
        before = recovered_runtime.call_trace(handle.task_id)
        diagnosis = reopened.diagnose(handle.task_id)
        assert diagnosis['category'] == 'interrupted'
        assert diagnosis['reason'] == 'user_interrupted'
        assert diagnosis['repair_layer'] == 'none'
        assert recovered_runtime.call_trace(handle.task_id) == before
        expected = '模型派发额度已用完（1/1）' if turn_limit == 1 else '可在当前会话追问'
        assert expected in diagnosis['next_action']

        followup = await reopened.followup(handle.task_id, '请继续生成说明')
        if turn_limit == 1:
            assert followup is None
        else:
            assert followup.session_id == handle.session_id
            assert (await reopened.wait(handle.task_id)).status == 'completed'

    asyncio.run(run())


def test_diagnose_classifies_model_failure_as_harness_candidate(tmp_path):
    class FailingAdapter:
        async def send(self, messages, tools):
            from personal_ai.domain.calls import ModelTimeout
            raise ModelTimeout()

    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(runtime, FailingAdapter)
        handle = await service.submit('测试失败')
        result = await service.wait(handle.task_id)
        assert result.status == 'failed'

        diagnosis = service.diagnose(handle.task_id)
        assert diagnosis['category'] == 'runtime_failure'
        assert diagnosis['reason'] == 'model_timeout'
        assert diagnosis['repair_layer'] == 'none'
        assert diagnosis['rsi_ready'] is False
        assert diagnosis['evidence']['attempt_ids']

    asyncio.run(run())


def test_runtime_failure_handoff_is_idempotent_and_keeps_diagnosis(tmp_path):
    class FailingAdapter:
        async def send(self, messages, tools):
            raise RuntimeError('unexpected runtime failure')

    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(runtime, FailingAdapter)
        handle = await service.submit('测试 Harness 交接')
        with pytest.raises(RuntimeError, match='unexpected runtime failure'):
            await service.wait(handle.task_id)

        first = service.handoff_repair(handle.task_id)
        second = service.handoff_repair(handle.task_id)
        assert first['repair_id'] == second['repair_id']
        repair = runtime.store.get_repair(first['repair_id'])
        assert repair['kind'] == 'runtime_harness'
        assert repair['status'] == 'needs_review'
        assert repair['trigger']['task_id'] == handle.task_id
        assert repair['history'][0]['stage'] == 'handoff'
        assert repair['history'][0]['diagnosis']['reason'] == 'RuntimeError'

    asyncio.run(run())


@pytest.mark.parametrize('change', ['new_attempt', 'status', 'reason'])
def test_stale_harness_diagnosis_does_not_leave_a_handoff(tmp_path, monkeypatch, change):
    from personal_ai.persistence.database import StateConflict

    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    service = RuntimeService(runtime, ImmediateAdapter)
    task_id, session_id = runtime.create_submission('技术任务', '检查材料', system_messages=lambda _: ())
    runtime.finish(task_id, session_id, 'failed', reason='RuntimeError')
    diagnosis = service.diagnose(task_id)
    if change == 'new_attempt':
        runtime.create_attempt(task_id, reason='manual_retry')
    elif change == 'status':
        runtime.finish(task_id, session_id, 'completed', reason='model_stop')
    else:
        runtime.finish(task_id, session_id, 'failed', reason='provider_connection')
    monkeypatch.setattr(service, 'diagnose', lambda _: diagnosis)

    with pytest.raises(StateConflict, match='失败轮次已变化'):
        service.handoff_repair(task_id)
    assert runtime.store.list_repairs() == []


def test_reply_commit_failure_preserves_storage_diagnosis_after_reopen(tmp_path):
    from personal_ai.persistence.database import StateConflict

    class Adapter:
        async def send(self, messages, tools):
            return ModelTurn(text='待保存正文', tokens=25)

    async def run():
        path = tmp_path / 'state.sqlite3'
        runtime = RuntimeStore(Store(path))
        with runtime.store.session() as db:
            db.execute("""CREATE TRIGGER reject_reply BEFORE INSERT ON runtime_artifacts
                           BEGIN SELECT RAISE(ABORT, 'storage fixture detail'); END""")
        service = RuntimeService(runtime, Adapter)
        handle = await service.submit('生成产物')
        result = await service.wait(handle.task_id)
        assert (result.status, result.reason) == ('failed', 'reply_commit_failed')

        def unexpected_adapter():
            pytest.fail('查询和恢复检查不得派发模型')

        reopened = RuntimeService(RuntimeStore(Store(path)), unexpected_adapter)
        status = reopened.status(handle.task_id)
        assert status['usage']['reported_tokens'] == 25
        assert status['artifacts'] == []
        assert not await reopened.resume_persisted(handle.task_id)
        diagnosis = reopened.diagnose(handle.task_id)
        assert diagnosis['reason'] == 'reply_commit_failed'
        assert diagnosis['repair_layer'] == 'none'
        assert '状态数据库' in diagnosis['next_action']
        assert 'storage fixture detail' not in str(diagnosis)
        with pytest.raises(StateConflict):
            reopened.handoff_repair(handle.task_id)

    asyncio.run(run())


def test_runtime_diagnose_does_not_route_provider_timeout_to_harness(tmp_path):
    class FailingAdapter:
        async def send(self, messages, tools):
            from personal_ai.domain.calls import ModelTimeout
            raise ModelTimeout()

    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(runtime, FailingAdapter)
        handle = await service.submit('供应商超时')
        await service.wait(handle.task_id)
        diagnosis = service.diagnose(handle.task_id)
        assert diagnosis['reason'] == 'model_timeout'
        assert diagnosis['repair_layer'] == 'none'
        with pytest.raises(StateConflict, match=rf'不适用 Harness 修复交接。请用 runtime-diagnose {handle.task_id}'):
            service.handoff_repair(handle.task_id)

    asyncio.run(run())


@pytest.mark.parametrize('reason', ['provider_http_503', 'provider_error', 'pi_settings'])
def test_runtime_preserves_worker_reason_and_does_not_handoff_provider_failures(tmp_path, reason):
    class FailingAdapter:
        async def send(self, messages, tools):
            from personal_ai.adapters.pi.runner import WorkerError
            raise WorkerError('private provider detail', reason=reason)

    async def run():
        runtime = RuntimeStore(Store(tmp_path / f'{reason}.sqlite3'))
        service = RuntimeService(runtime, FailingAdapter)
        handle = await service.submit('供应商或配置错误')
        with pytest.raises(Exception):
            await service.wait(handle.task_id)
        diagnosis = service.diagnose(handle.task_id)
        assert diagnosis['reason'] == reason
        assert diagnosis['repair_layer'] == 'none'
        with pytest.raises(StateConflict, match=rf'不适用 Harness 修复交接。请用 runtime-diagnose {handle.task_id}'):
            service.handoff_repair(handle.task_id)

    asyncio.run(run())


def test_runtime_diagnose_routes_provider_protocol_error_away_from_harness(tmp_path):
    class FailingAdapter:
        async def send(self, messages, tools):
            from personal_ai.domain.calls import ModelProviderError
            raise ModelProviderError('provider_protocol')

    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(runtime, FailingAdapter)
        handle = await service.submit('协议状态错误')
        await service.wait(handle.task_id)
        diagnosis = service.diagnose(handle.task_id)
        assert diagnosis['reason'] == 'provider_protocol'
        assert diagnosis['repair_layer'] == 'none'
        assert '重新建立会话' in diagnosis['next_action']
        assert '/retry' in diagnosis['next_action']

    asyncio.run(run())


@pytest.mark.parametrize('text', ['', '断流前已显示的正文'])
def test_provider_failure_preserves_streamed_text_only_as_unfinished_history(tmp_path, text):
    from personal_ai.domain.calls import ModelProviderError

    class FailingAdapter:
        progress = None

        def bind_model_call(self, call_id):
            self.call_id = call_id

        async def send(self, messages, tools):
            if text:
                self.progress({'type': 'text', 'text': text, 'model_call_id': self.call_id})
            raise ModelProviderError('provider_connection')

    async def run():
        store = Store(tmp_path / 'state.sqlite3')
        runtime = RuntimeStore(store)
        service = RuntimeService(runtime, FailingAdapter)
        handle = await service.submit('核对断流后的记录')
        result = await service.wait(handle.task_id)
        assert (result.status, result.reason) == ('failed', 'provider_connection')
        assert runtime.artifacts(handle.task_id) == []
        assert not runtime.partial_response(handle.task_id)['available']

        reopened = RuntimeService(RuntimeStore(Store(store.path)), None)
        call, = runtime.call_trace(handle.task_id)['model_calls']
        assert (call['status'], call['stop_reason']) == ('failed', 'provider_connection')
        action = reopened.diagnose(handle.task_id)['next_action']
        assert f'runtime-chat --resume {handle.session_id}' in action
        assert '显式重试会按原输入开启新轮次' in action
        assert reopened.interactive_history(handle.session_id)['messages'][1:] == (
            [{'role': 'assistant', 'content': text, 'interrupted': True}] if text else []
        )

    asyncio.run(run())


@pytest.mark.parametrize(('reason', 'label'), [('provider_connection', '连接失败'), ('provider_http_529', 'HTTP 529')])
@pytest.mark.parametrize('configuration_changed', [False, True])
def test_runtime_diagnose_reports_retry_count_for_the_failed_call(tmp_path, reason, label, configuration_changed):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('核对供应商故障')
    session = runtime.create_session(task)
    earlier = runtime.start_model_call(task, session, 1)
    runtime.event(task, session, 'model_provider_retry', {'reason': reason, 'model_call_id': earlier})
    runtime.finish_model_call(earlier, status='completed', stop_reason='stop')
    current = runtime.start_model_call(task, session, 2)
    runtime.event(task, session, 'model_provider_retry', {'reason': reason, 'model_call_id': current})
    runtime.finish_model_call(current, status='failed', stop_reason=reason)
    runtime.finish(task, session, 'failed', reason=reason)
    before = runtime.call_trace(task), runtime.events(task)

    def validate_model(selection):
        if configuration_changed:
            raise StateConflict('冻结的模型配置已变化，请恢复原配置后续跑')

    diagnosis = RuntimeService(runtime, None).diagnose(task, validate_frozen_model=validate_model)

    assert diagnosis['repair_layer'] == 'none'
    assert label in diagnosis['next_action']
    assert '本次模型调用记录了 1 次自动重试' in diagnosis['next_action']
    assert ('冻结的模型配置已变化' in diagnosis['next_action']) is configuration_changed
    assert ('确认服务恢复后再决定是否显式重试' in diagnosis['next_action']) is not configuration_changed
    assert (runtime.call_trace(task), runtime.events(task)) == before


def test_runtime_handoff_rejects_completed_task(tmp_path):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(runtime, ImmediateAdapter)
        handle = await service.submit('完成任务')
        await service.wait(handle.task_id)
        before = runtime.call_trace(handle.task_id)
        with pytest.raises(StateConflict, match=rf'当前任务状态为 completed.*runtime-diagnose {handle.task_id}'):
            service.handoff_repair(handle.task_id)
        assert runtime.store.list_repairs(runtime_task_id=handle.task_id) == []
        assert runtime.call_trace(handle.task_id) == before

    asyncio.run(run())


def test_runtime_diagnose_keeps_exhausted_model_budget_out_of_harness(tmp_path):
    from personal_ai.persistence.database import StateConflict

    class UnusedAdapter:
        async def send(self, messages, tools):
            pytest.fail('额度耗尽时不得调用模型')

    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(runtime, UnusedAdapter, max_turns=0)
        handle = await service.submit('预算已耗尽的任务')
        result = await service.wait(handle.task_id)
        assert (result.status, result.reason) == ('iteration_limit', 'max_turns')
        diagnosis = service.diagnose(handle.task_id)
        assert diagnosis['repair_layer'] == 'none'
        assert '额度' in diagnosis['next_action']
        with pytest.raises(StateConflict):
            service.handoff_repair(handle.task_id)
        assert runtime.model_calls(handle.task_id) == []
        assert runtime.store.list_repairs() == []
        assert service.status(handle.task_id)['usage']['model_turns_remaining'] == 0

    asyncio.run(run())


@pytest.mark.parametrize('requested,expected', [(None, 3), (0, 0), (1, 1), (20, 3)])
def test_submission_model_limit_only_tightens_and_stays_frozen(tmp_path, requested, expected):
    async def run():
        path = tmp_path / 'state.sqlite3'
        runtime = RuntimeStore(Store(path))
        service = RuntimeService(runtime, ImmediateAdapter, max_turns=3)
        handle = await service.submit('受限任务', model_call_limit=requested)
        assert runtime.task(handle.task_id)['model_call_limit'] == expected
        assert (await service.wait(handle.task_id)).status == ('iteration_limit' if expected == 0 else 'completed')
        reopened = RuntimeService(RuntimeStore(Store(path)), ImmediateAdapter, max_turns=99)
        for _ in range(max(0, expected - 1)):
            assert await reopened.followup(handle.task_id, '继续解释') == handle
            await reopened.wait(handle.task_id)
        assert await reopened.followup(handle.task_id, '超过冻结额度') is None
        assert len(runtime.model_calls(handle.task_id)) == expected
        assert reopened.status(handle.task_id)['usage']['model_turns_remaining'] == 0

    asyncio.run(run())


def test_installed_trial_freezes_criteria_and_does_not_publish(tmp_path):
    import json
    from personal_ai.skills.library import SkillLibrary
    from personal_ai.persistence.database import StateConflict

    async def run():
        store = Store(tmp_path / 'state.sqlite3')
        library = SkillLibrary(store)
        source = tmp_path / 'skill'
        source.mkdir()
        (source / 'SKILL.md').write_text('# 原始流程\n按原始材料解释。')
        installed = library.install_local(source, personal=True)
        runtime = RuntimeStore(store)
        service = RuntimeService(runtime, ImmediateAdapter,
                                 skill_resolver=lambda scope, version: library.trial_document(version))
        normal = await service.submit('解释项目', skill_scope='installed', skill_version=installed['version'])
        assert (await service.wait(normal.task_id)).status == 'completed'
        grant = {'version': installed['version'], 'digest': installed['digest'], 'criteria': '解释入口与调用链'}
        handle = await service.submit('解释项目', skill_scope='installed', skill_version=installed['version'], skill_trial=grant)
        assert (await service.wait(handle.task_id)).status == 'completed'
        with store.session() as db:
            event = db.execute("SELECT detail FROM runtime_events WHERE task_id=? AND type='skill_trial_authorized'", (handle.task_id,)).fetchone()
        assert json.loads(event[0]) == grant
        assert any('解释入口与调用链' in message.content for message in runtime.messages(handle.session_id))
        assert library.detail(installed['version'])['status'] == 'pending'
        (source / 'SKILL.md').write_text('# 已修改原文件')
        assert '原始流程' in library.trial_document(installed['version'])['markdown']
        with pytest.raises(StateConflict, match='变化'):
            await service.submit('解释项目', skill_scope='installed', skill_version=installed['version'],
                                 skill_trial=grant | {'digest': 'wrong'})
    asyncio.run(run())


@pytest.mark.parametrize(('long_skill', 'context_window', 'deferred'), [
    (False, None, False), (True, None, True), (True, 32000, False), (True, 17500, True), (True, 4096, True),
])
def test_installed_skill_resources_are_readable_but_state_and_writes_are_denied(tmp_path, long_skill, context_window, deferred):
    from personal_ai.skills.library import SkillLibrary
    from personal_ai.capabilities.registry import ToolRegistry

    async def run():
        state = tmp_path / 'state'
        state.mkdir()
        workspace = tmp_path / 'work'
        workspace.mkdir()
        library = SkillLibrary(Store(state / 'state.sqlite3'))
        source = tmp_path / 'reader'
        source.mkdir()
        (source / 'SKILL.md').write_text('# 流程\n资源目录 ${CLAUDE_SKILL_DIR}\n读取 references/guide.md' + ('\n详细操作说明。' * 2000 if long_skill else ''))
        (source / 'references').mkdir()
        (source / 'references/guide.md').write_text('固定资源内容')
        installed = library.install_local(source)
        policies = []
        def policy_factory():
            policy = PolicyReview(allowed_roots=(workspace,), writable_roots=(workspace,))
            policies.append(policy)
            return policy
        runtime = RuntimeStore(library.store)
        resource = library.runtime_resources(installed['version'])['root'] / 'references/guide.md'
        executed = []
        class Adapter:
            def __init__(self):
                self.calls = 0
            async def send(self, messages, tools):
                self.calls += 1
                if self.calls == 1:
                    return ModelTurn(tool_calls=(ToolCall('resource', 'read', {'path': str(resource)}),),
                                     stop_reason='tool_calls')
                assert any('固定资源内容' in str(message.content) for message in messages)
                return ModelTurn(text='已读取固定资源')
        class Gateway:
            async def execute(self, call, binding):
                executed.append(call.arguments['path'])
                return ToolResult('ok', resource.read_text())
        service = RuntimeService(runtime, Adapter, gateway_factory=Gateway, permission_factory=PermissionBroker,
            policy_factory=policy_factory, skill_resolver=lambda scope, version: library.trial_document(version),
            skill_resources=library.runtime_resources, model_adapter_factory=lambda _: Adapter())
        selection = {'context_window': context_window, 'max_output_tokens': 1024} if context_window else None
        handle = await service.submit('阅读资源', skill_scope='installed', skill_version=installed['version'],
            model_selection=selection, skill_trial={'version': installed['version'], 'digest': installed['digest'], 'criteria': '解释资源'})
        assert (await service.wait(handle.task_id)).status == 'completed'
        assert executed == [str(resource)]
        messages = runtime.messages(handle.session_id)
        if deferred:
            assert any('初次 limit 建议 10 行' in m.content and '第 1 行：流程' in m.content for m in messages)
            assert not any('详细操作说明。' in m.content for m in messages)
            assert policies[-1].skill_invocation_path.read_text().endswith('ARGUMENTS: 阅读资源')
        else:
            user = next(m.content for m in messages if m.role == 'user')
            assert user.endswith('ARGUMENTS: 阅读资源')
            assert f'资源目录 {resource.parent.parent}' in user
            assert ('详细操作说明。' in user) is long_skill
        paths = library.runtime_resources(installed['version'])
        resource = paths['root'] / 'references/guide.md'
        registry = ToolRegistry()
        read = ToolCall('read-1', 'read', {'path': str(resource)})
        policy = policies[-1]
        broker = runtime.permission_broker(handle.task_id)
        assert broker.review(read, registry.get('read')).allowed
        assert policy.review(read, registry.get('read')).allowed
        other = ToolCall('read-2', 'read', {'path': str(state / 'state.sqlite3')})
        assert not broker.review(other, registry.get('read')).allowed
        assert not policy.review(other, registry.get('read')).allowed
        write = ToolCall('write-1', 'write', {'path': str(resource), 'content': 'changed'})
        assert not policy.review(write, registry.get('write')).allowed
        system = next(m.content for m in runtime.messages(handle.session_id) if m.role == 'system')
        assert '${CLAUDE_SKILL_DIR} 表示这个固定资源目录' in system
        assert 'ARGUMENTS: 阅读资源' not in system
        assert library.read_file(installed['version'], 'SKILL.md')[0].decode().count('${CLAUDE_SKILL_DIR}') == 1
        assert library.detail(installed['version'])['status'] == 'pending'
    asyncio.run(run())


@pytest.mark.parametrize('loading', ['full', 'long', 'context_budget'])
def test_installed_skill_arguments_stay_in_user_message(tmp_path, loading):
    deferred = loading != 'full'
    from personal_ai.skills.library import SkillLibrary

    async def run():
        library = SkillLibrary(Store(tmp_path / 'state.sqlite3'))
        source = tmp_path / 'reader'
        source.mkdir()
        markdown = ('---\narguments: [target, context, format]\n---\n# 指引\n会话 ${CLAUDE_SESSION_ID}\n处理 $target、$ARGUMENTS[1]、$2 和 $format。\n'
                    + ('逐步阅读。\n' * 1000 if loading == 'long' else ''))
        (source / 'SKILL.md').write_text(markdown)
        version = library.install_local(source)['version']
        runtime = RuntimeStore(library.store)
        runtime.create_task('尚未创建会话的既有任务')
        service = RuntimeService(runtime, ImmediateAdapter, permission_factory=PermissionBroker,
                                 policy_factory=PolicyReview, skill_resources=library.runtime_resources,
                                 skill_resolver=lambda scope, version: library.trial_document(version))
        prompt = '"项目 A" "${CLAUDE_SESSION_ID}"'
        if loading == 'context_budget':
            service.max_context_chars = 50
        task = await service.submit(prompt, skill_scope='installed', skill_version=version, start_paused=True)
        assert task.session_id != task.task_id
        messages = runtime.messages(task.session_id)
        system = next(m.content for m in messages if m.role == 'system')
        user = next(m.content for m in messages if m.role == 'user')
        assert '项目 A' not in system
        assert '参数表' not in system and '参数表' not in user
        if deferred:
            from personal_ai.capabilities.registry import ToolRegistry
            from personal_ai.persistence.database import StateConflict

            digest = runtime.skill_invocation_digest(task.task_id)
            path = tmp_path / 'skill-invocations' / f'{digest}.md'
            expected = f'# 指引\n会话 {task.session_id}\n处理 项目 A、{task.session_id}、$2 和 。\n'
            if loading == 'long':
                expected += '逐步阅读。\n' * 1000
            assert user == prompt
            assert path.name in system and str(path) not in system
            assert path.read_text() == expected
            assert sha256(path.read_bytes()).hexdigest() == digest
            assert path.stat().st_mode & 0o777 == 0o400
            grant = runtime.permission_broker(task.task_id)
            policy = await service._task_policy(runtime.task(task.task_id), grant)
            binding = ToolRegistry().get('read')
            read = ToolCall('derived', 'read', {'path': str(path)})
            assert grant.review(read, binding).allowed and policy.review(read, binding).allowed
            from personal_ai.adapters.pi.model import PiModelAdapter

            adapter = PiModelAdapter(None)
            adapter._policy = policy
            adapter._permission = grant
            adapter._active_tools = ('read',)
            assert str(path) in adapter._with_tool_permissions('读取正文')
            other = await service.submit('其他用户输入', start_paused=True)
            other_policy = await service._task_policy(runtime.task(other.task_id), None)
            assert not other_policy.review(read, binding).allowed
            if loading == 'long':
                assert await service.resume(task.task_id)
                assert (await service.wait(task.task_id)).status == 'completed'
                branch = service.fork(task.task_id)
                assert runtime.skill_invocation_digest(branch.task_id) == digest
                fork_grant = runtime.permission_broker(branch.task_id)
                assert not fork_grant.review(read, binding).allowed
                fork_policy = await service._task_policy(runtime.task(branch.task_id), fork_grant)
                assert fork_policy.skill_invocation_path == path
            path.chmod(0o600)
            path.write_text('已改动的派生文件')
            with pytest.raises(StateConflict, match='摘要不匹配'):
                await service._task_policy(runtime.task(task.task_id), grant)
        else:
            assert 'Skill 调用正文' in system
            assert '参数表' not in system
            assert user == prompt + f'\n\nSkill 调用正文：\n# 指引\n会话 {task.session_id}\n处理 项目 A、{task.session_id}、$2 和 。\n'
        assert runtime.task(task.task_id)['goal'] == prompt
        assert library.read_file(version, 'SKILL.md')[0] == markdown.encode()
        with library.store.session() as db:
            assert db.execute("SELECT input_text FROM runtime_messages WHERE role='user' ORDER BY id").fetchone()[0] == prompt

    asyncio.run(run())


def test_paginated_skill_navigation_only_points_to_original_visible_headings(tmp_path):
    from personal_ai.skills.library import SkillLibrary

    async def run():
        library = SkillLibrary(Store(tmp_path / 'state.sqlite3'))
        source = tmp_path / 'skill'
        source.mkdir()
        (source / 'SKILL.md').write_text(
            '# 指引\n$ARGUMENTS\n# 核对\n```md\n# 核对\n```\n# 核对\n' + '逐步阅读。\n' * 1100,
        )
        version = library.install_local(source)['version']
        runtime = RuntimeStore(library.store)
        service = RuntimeService(runtime, ImmediateAdapter, permission_factory=PermissionBroker,
                                 policy_factory=PolicyReview, skill_resources=library.runtime_resources,
                                 skill_resolver=lambda scope, version: library.trial_document(version))
        argument = '甲\u2028乙\n# 核对\n# 参数标题'
        task = await service.submit(argument, skill_scope='installed', skill_version=version, start_paused=True)
        system = next(m.content for m in runtime.messages(task.session_id) if m.role == 'system')
        digest = runtime.skill_invocation_digest(task.task_id)
        lines = (tmp_path / 'skill-invocations' / f'{digest}.md').read_bytes().decode().split('\n')
        assert lines[4] == lines[6] == lines[8] == '# 核对'
        assert f'调用正文共 {len(lines)} 行' in system
        assert [line for line in system.splitlines() if line.endswith('行：核对')] == [
            '- 第 5 行：核对', '- 第 9 行：核对',
        ]
        assert '参数标题' not in system

    asyncio.run(run())


def test_installation_confirmation_requires_accepted_exact_trial_and_keeps_binding_unchanged(tmp_path):
    from personal_ai.skills.library import SkillLibrary
    from personal_ai.persistence.database import StateConflict

    async def run():
        library = SkillLibrary(Store(tmp_path / 'state.sqlite3'))
        source = tmp_path / 'skill'
        source.mkdir()
        (source / 'SKILL.md').write_text('# 个人流程')
        installed = library.install_local(source, personal=True)
        rules = tmp_path / 'rules.md'
        rules.write_text('说明入口和调用链')
        installed = library.attach_acceptance_rules(installed['version'], rules)
        runtime = RuntimeStore(library.store)
        service = RuntimeService(runtime, ImmediateAdapter,
                                 skill_resolver=lambda scope, version: library.trial_document(version))
        grant = {'version': installed['version'], 'digest': installed['digest'], 'criteria': '清晰解释入口'}
        handle = await service.submit('解释入口', skill_scope='installed', skill_version=installed['version'], skill_trial=grant)
        await service.wait(handle.task_id)
        artifact = runtime.artifacts(handle.task_id)[-1]['id']
        with pytest.raises(StateConflict, match='已接受'):
            library.confirm_trial(installed['version'], task_id=handle.task_id, artifact_id=artifact, note='已核对')
        runtime.accept_artifact(handle.task_id, artifact)
        result = library.confirm_trial(installed['version'], task_id=handle.task_id, artifact_id=artifact, note='已核对')
        assert result['status'] == 'verified'
        assert result['review']['criteria'] == '清晰解释入口'
        library.bind('项目甲', installed['version'])
        assert library.require_binding('项目甲', installed['version'])['id'] == installed['version']
        assert library.bind('项目甲', installed['version'])['changed'] is False
        # 正式调用也使用同一冻结规则，不能只在试用时注入。
        bound_service = RuntimeService(runtime, ImmediateAdapter,
            skill_resolver=lambda scope, version, project: library.require_binding(project, version))
        regular = await bound_service.submit('正式解释入口', skill_scope='installed',
            skill_version=installed['version'], project_key='项目甲')
        await bound_service.wait(regular.task_id)
        prompts = [message.content for message in runtime.messages(regular.session_id) if message.role == 'system']
        assert sum('说明入口和调用链' in prompt for prompt in prompts) == 1
        assert not any('本次为待验 Skill 试用' in prompt for prompt in prompts)
        import json
        with library.store.session() as db:
            event = db.execute("SELECT detail FROM runtime_events WHERE task_id=? AND type='installed_skill_selected'",
                               (regular.task_id,)).fetchone()
            assert json.loads(event['detail'])['rules_digest'] == result['acceptance_rules']['digest']
        with pytest.raises(StateConflict, match='未启用'):
            library.require_binding('项目乙', installed['version'])
        assert library.unbind('项目甲', installed['version'])['changed']
        assert library.bindings('项目甲') == []
        library.bind('项目甲', installed['version'])
        reconfirmed = library.confirm_trial(installed['version'], task_id=handle.task_id, artifact_id=artifact, note='已核对')
        assert reconfirmed['review'] == result['review']
        assert reconfirmed['status'] == result['status'] == 'verified'
        assert [row['version'] for row in reconfirmed['project_bindings']] == [installed['version']]
        with pytest.raises(StateConflict, match='覆盖'):
            library.confirm_trial(installed['version'], task_id=handle.task_id, artifact_id=artifact, note='新的结论')
        with library.store.session() as db:
            assert db.execute('SELECT published_by_evaluation FROM skill_versions WHERE id=?', (installed['version'],)).fetchone()[0] is None
            assert not db.execute("SELECT 1 FROM settings WHERE key LIKE 'project_skill_digest:%'").fetchone()
        (source / 'SKILL.md').write_text('# 新流程')
        new = library.install_local(source, personal=True)
        assert new['status'] == 'pending' and new['review'] is None
        assert new['acceptance_rules']['digest'] == installed['acceptance_rules']['digest']
        with pytest.raises(StateConflict, match='同一固定版本'):
            library.confirm_trial(new['version'], task_id=handle.task_id, artifact_id=artifact, note='沿用旧产物')
    asyncio.run(run())


def test_bound_skill_task_keeps_frozen_selection_after_project_disabled(tmp_path):
    from personal_ai.skills.library import SkillLibrary
    from personal_ai.persistence.database import StateConflict

    async def run():
        library = SkillLibrary(Store(tmp_path / 'state.sqlite3'))
        source = tmp_path / 'external'
        source.mkdir()
        (source / 'SKILL.md').write_text('# 外部工作流')
        item = library.install_local(source)
        runtime = RuntimeStore(library.store)
        def resolve(scope, version, project=None):
            return library.require_binding(project, version) if project else library.trial_document(version)
        service = RuntimeService(runtime, ImmediateAdapter, skill_resolver=resolve)
        trial = await service.submit('试用', skill_scope='installed', skill_version=item['version'],
            skill_trial={'version': item['version'], 'digest': item['digest'], 'criteria': '按流程回答'})
        await service.wait(trial.task_id)
        artifact = runtime.artifacts(trial.task_id)[-1]['id']
        runtime.accept_artifact(trial.task_id, artifact)
        library.confirm_trial(item['version'], task_id=trial.task_id, artifact_id=artifact, note='满足标准')
        library.bind('项目甲', item['version'])
        task = await service.submit('正式任务', skill_scope='installed', skill_version=item['version'],
                                    project_key='项目甲', start_paused=True)
        library.unbind('项目甲', item['version'])
        with pytest.raises(StateConflict, match='未启用'):
            await service.submit('新任务', skill_scope='installed', skill_version=item['version'], project_key='项目甲')
        await service.resume(task.task_id)
        assert (await service.wait(task.task_id)).status == 'completed'
        assert runtime.task(task.task_id)['skill_version'] == item['version']
        with library.store.session() as db:
            assert db.execute("SELECT 1 FROM runtime_events WHERE task_id=? AND type='installed_skill_selected'", (task.task_id,)).fetchone()
        assert library.detail(item['version'])['review']['artifact_id'] == artifact
    asyncio.run(run())


@pytest.mark.parametrize('state', ['declared', 'revoked'])
def test_diagnose_permission_denial_uses_current_grant_and_attempt(tmp_path, state):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    service = RuntimeService(runtime, ImmediateAdapter, permission_factory=PermissionBroker)
    task_id, session = runtime.create_submission('核对分支', '核对分支', system_messages=lambda _: (),
                                                 permission=PermissionBroker())
    record = runtime.record_tool_call(task_id, session, ToolCall('shell', 'bash'),
                                      status='denied', reason='permission_not_authorized')
    runtime.finish(task_id, session, 'blocked', reason='permission_not_authorized')
    if state == 'revoked':
        runtime.set_permission(task_id, PermissionBroker(state='revoked'), session_id=session)

    before = runtime.call_trace(task_id)
    diagnosis = service.diagnose(task_id)
    assert diagnosis['category'] == 'waiting_user'
    assert diagnosis['repair_layer'] == 'none'
    assert diagnosis['evidence']['tool_call_ids'] == [record]
    assert runtime.call_trace(task_id) == before
    action = diagnosis['next_action']
    assert f'runtime-trace {task_id} --attempt-id ' in action
    if state == 'declared':
        assert 'bash' in action and '/authorize' in action
    else:
        assert '已撤回' in action and '/authorize' not in action


def test_read_path_diagnosis_does_not_request_more_authorization(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    service = RuntimeService(runtime, ImmediateAdapter)
    task_id, session = runtime.create_submission('读取资料', '生成说明', system_messages=lambda _: ())
    for index, reason in enumerate(('read_path_not_found', 'read_target_is_directory')):
        runtime.record_tool_call(task_id, session, ToolCall(str(index), 'read'), status='denied', reason=reason)
    runtime.finish(task_id, session, 'blocked', reason='tool_proposal_limit')
    diagnosis = service.diagnose(task_id)
    assert '2 次读取因路径或目标类型不适用' in diagnosis['next_action']
    assert '超出授权范围' not in diagnosis['next_action']
    assert '不表示需要扩大材料授权' in diagnosis['next_action']


@pytest.mark.parametrize('mode,calls,proposals', [('interactive', None, None), ('background', 8, 16)])
def test_default_tool_caps_distinguish_interactive_and_background(tmp_path, mode, calls, proposals):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(runtime, ImmediateAdapter)
        handle = await service.submit('检查预算', mode=mode, start_paused=True)
        task = runtime.task(handle.task_id)
        assert task['tool_call_limit'] == calls
        assert task['tool_proposal_limit'] == proposals
        assert task['context_chars_limit'] is None
        await service.shutdown()
    asyncio.run(run())


@pytest.mark.parametrize('mode,service_limit,requested,expected', [
    ('interactive', 3, None, 3),
    ('interactive', 3, 5, 3),
    ('interactive', None, 2, 2),
    ('interactive', None, 0, 0),
    ('background', None, 12, 8),
    ('background', None, 2, 2),
])
def test_tool_call_cap_freezes_and_counts_separately_from_proposals(tmp_path, mode, service_limit, requested, expected):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(runtime, ImmediateAdapter, max_tool_calls=service_limit, max_tool_proposals=12)
        handle = await service.submit('检查预算', mode=mode, tool_call_limit=requested,
                                      tool_proposal_limit=10, start_paused=True)
        task_id = handle.task_id
        task = runtime.task(task_id)
        assert task['tool_call_limit'] == expected
        assert task['tool_proposal_limit'] == 10
        for _ in range(expected):
            assert runtime.reserve_tool_proposal(task_id)
            assert runtime.reserve_tool_call(task_id)
        assert runtime.reserve_tool_proposal(task_id)
        assert not runtime.reserve_tool_call(task_id)
        task = runtime.task(task_id)
        assert task['tool_calls'] == expected
        assert task['tool_proposals'] == expected + 1
        await service.shutdown()
    asyncio.run(run())


@pytest.mark.parametrize('text', ['中文内容', '🙂🚀'])
@pytest.mark.parametrize('explicit_limit', [None, 10000])
def test_manual_compaction_honors_model_bytes_without_rewriting_history(tmp_path, text, explicit_limit):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(runtime, ImmediateAdapter,
                                 model_adapter_factory=lambda _: ImmediateAdapter())
        handle = await service.submit('保留用户要求', model_selection={
            'context_window': 4096, 'max_output_tokens': 1024,
        })
        assert (await service.wait(handle.task_id)).status == 'completed'
        for index in range(12):
            runtime.append_message(handle.session_id, Message('assistant', f'{index}: ' + text * 40))
        runtime.append_message(handle.session_id, Message('assistant', '最新结论'))
        with runtime.store.session() as db:
            db.execute('UPDATE runtime_tasks SET context_chars_limit=? WHERE id=?',
                       (explicit_limit, handle.task_id))
        original, _ = runtime.model_messages(handle.session_id, from_transcript=True)
        assert sum(len(m.content) for m in original) < 2304
        assert sum(len(m.content.encode('utf-8')) for m in original) > 3072

        result = await service.compact(handle.task_id)
        assert result['changed']
        projected, _ = runtime.model_messages(handle.session_id)
        assert sum(len(m.content.encode('utf-8')) for m in projected) <= 2304
        assert Message('user', '保留用户要求') in projected
        assert projected[-1].content == '最新结论'
        assert runtime.model_messages(handle.session_id, from_transcript=True)[0] == original
        assert (await service.compact(handle.task_id))['changed'] is False
        await service.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize('location', ['workspace', 'outside', 'reference', 'hook_context', 'other_hook_context'])
def test_read_authorization_preflights_effective_roots_before_dispatch(tmp_path, location):
    async def run():
        workspace = tmp_path / 'workspace'
        workspace.mkdir()
        material = (workspace if location == 'workspace' else tmp_path) / 'material.txt'
        material.write_text('合成材料')
        (tmp_path / 'state').mkdir()
        runtime = RuntimeStore(Store(tmp_path / 'state' / 'tickets.sqlite3'))
        service = RuntimeService(runtime, ImmediateAdapter, permission_factory=PermissionBroker,
            policy_factory=lambda: PolicyReview(allowed_roots=(workspace,)))
        handle = await service.submit('读取材料', start_paused=True,
                                      references=[str(material)] if location == 'reference' else ())
        if location in {'hook_context', 'other_hook_context'}:
            session_id = handle.session_id if location == 'hook_context' else handle.session_id + 1
            material = runtime.save_hook_context_file(session_id, b'fixture')
        before = runtime.permission(handle.task_id)
        arguments = dict(expires_at=datetime.now(timezone.utc) + timedelta(minutes=5), read_files=[str(material)])
        if location in {'outside', 'other_hook_context'}:
            with pytest.raises(ValueError, match='--reference'):
                await service.authorize(handle.task_id, {'document.read'}, **arguments)
            assert runtime.permission(handle.task_id) == before
            assert not any(event['type'] == 'permission_authorized' for event in runtime.events(handle.task_id))
        else:
            assert await service.authorize(handle.task_id, {'document.read'}, **arguments)
            assert runtime.permission_broker(handle.task_id).effective_state == 'authorized'
        if location == 'hook_context':
            broker = runtime.permission_broker(handle.task_id)
            policy = await service._task_policy(runtime.task(handle.task_id), broker, session_id=handle.session_id)
            assert policy._read({'path': str(material)}).allowed
            broker.read_files = None
            assert not policy._read({'path': str(material)}).allowed
            broker.read_files = frozenset({str(material)})
            broker.revoke()
            assert not policy._read({'path': str(material)}).allowed
        assert service.status(handle.task_id)['status'] == 'paused'
        assert service.status(handle.task_id)['usage']['model_calls'] == 0
        assert runtime.tool_calls(handle.task_id) == []
        await service.shutdown()

    asyncio.run(run())


def test_read_scope_preflight_cannot_overwrite_concurrent_revocation(tmp_path):
    from personal_ai.persistence.database import StateConflict
    async def run():
        material = tmp_path / 'material.txt'
        material.write_text('合成材料')
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(runtime, ImmediateAdapter, permission_factory=PermissionBroker,
                                 policy_factory=lambda: PolicyReview(allowed_roots=(tmp_path,)))
        handle = await service.submit('核对材料', start_paused=True)
        entered, released = asyncio.Event(), asyncio.Event()
        original = service._task_policy

        async def delayed(task, permission, *, session_id=None):
            entered.set()
            await released.wait()
            return await original(task, permission, session_id=session_id)

        service._task_policy = delayed
        pending = asyncio.create_task(service.authorize(handle.task_id, {'document.read'},
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5), read_files=[str(material)]))
        await entered.wait()
        assert await service.revoke(handle.task_id)
        released.set()
        with pytest.raises(StateConflict, match='路径预检期间授权已变化'):
            await pending
        assert runtime.permission_broker(handle.task_id).state == 'revoked'
        await service.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize('phase', ['slot', 'hook', 'model'])
def test_interrupting_manual_compaction_keeps_original_projection(tmp_path, phase):
    waiting_for_slot = phase == 'slot'

    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        waiting = asyncio.Event()
        started = asyncio.Event()
        closed = []
        lifecycle = []

        class Slot(asyncio.Semaphore):
            async def acquire(self):
                waiting.set()
                return await super().acquire()

        class SlowAdapter:
            async def send(self, messages, tools):
                started.set()
                await asyncio.Future()

            async def close(self):
                closed.append(True)

        slot = Slot(0 if waiting_for_slot else 1)
        async def before(_):
            lifecycle.append('before')
            if phase == 'hook':
                started.set()
                await asyncio.Future()

        hooks = RuntimeHooks({'before_compact': before,
                              'after_compact': lambda _: lifecycle.append('after')})
        service = RuntimeService(runtime, SlowAdapter, execution_slots=slot, hooks=hooks)
        task, session = runtime.create_submission(
            '摘要测试', '保留原始上下文', mode='interactive', system_messages=lambda _: (),
            model_call_limit=3, model_selection={'context_window': 8192, 'max_output_tokens': 1024},
        )
        runtime.complete_reply(task, session, '原始回复', turn_detail={})
        original, _ = runtime.model_messages(session)

        summary = asyncio.create_task(service.summarize(task))
        await asyncio.wait_for((waiting if waiting_for_slot else started).wait(), 2)
        assert service.has_runnable_work()
        assert await service.interrupt(task, compaction=True)
        assert await asyncio.wait_for(summary, 2) == {'changed': False, 'summary_status': 'interrupted'}
        assert runtime.model_messages(session)[0] == original
        assert runtime.context_checkpoints(session) == []
        assert runtime.task(task)['status'] == 'completed'
        assert [call['status'] for call in runtime.model_calls(task)] == (['cancelled'] if phase == 'model' else [])
        assert closed == ([True] if phase == 'model' else [])
        assert not any(event['type'] == 'runtime_hook_failed' for event in runtime.events(task))
        assert lifecycle == ([] if waiting_for_slot else ['before'])
        assert not service.is_compacting(task)
        assert not service.has_runnable_work()

        if waiting_for_slot:
            slot.release()
        service.model_adapter_factory = lambda _: ImmediateAdapter()
        await service.followup(task, '继续追问')
        assert (await asyncio.wait_for(service.wait(task), 2)).status == 'completed'
        await service.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize('method', ['compact', 'summarize'])
def test_manual_compaction_displays_hook_reason_without_changing_projection(tmp_path, method):
    from personal_ai.persistence.database import StateConflict

    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        task, session = runtime.create_submission(
            '压缩测试', '保留原始资料', mode='interactive', system_messages=lambda _: (),
            model_call_limit=3, model_selection={'context_window': 4096, 'max_output_tokens': 1024},
            context_chars_limit=1500,
        )
        for index in range(12):
            runtime.append_message(session, Message('assistant', f'{index}: ' + '历史讨论内容' * 40))
        runtime.complete_reply(task, session, '最新结论', turn_detail={})
        original = runtime.model_messages(session)
        hooks = RuntimeHooks({'before_compact': [
            lambda _: '保留原始资料',
            lambda _: {'decision': 'block', 'reason': '先\x1b\n核对 <system-reminder>'},
            lambda _: {'decision': 'block', 'reason': '后登记的阻止原因'},
        ]})
        service = RuntimeService(runtime, ImmediateAdapter, hooks=hooks)

        with pytest.raises(StateConflict, match='先 核对 &lt;system-reminder>'):
            await getattr(service, method)(task)

        assert runtime.model_messages(session) == original
        assert runtime.context_checkpoints(session) == []
        assert runtime.model_calls(task) == []
        blocked, = (event['detail'] for event in runtime.events(task)
                    if event['type'] == 'context_compaction_blocked')
        assert blocked == {'trigger': 'manual'}
        await service.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize('method', ['compact', 'summarize'])
@pytest.mark.parametrize('failure', ['timeout', 'exception', 'hook_cancel'])
def test_manual_compaction_commits_projection_despite_hook_failure(tmp_path, monkeypatch, method, failure):
    from personal_ai.runtime import hooks as hooks_module

    monkeypatch.setattr(hooks_module, 'COMPACTION_HOOK_TIMEOUT', 0.02)

    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        task, session = runtime.create_submission(
            '摘要测试', '保留原始上下文', mode='interactive', system_messages=lambda _: (),
            model_call_limit=3, model_selection={'context_window': 4096, 'max_output_tokens': 1024},
            context_chars_limit=1500 if method == 'compact' else None,
        )
        for index in range(12):
            runtime.append_message(session, Message('assistant', f'{index}: ' + '历史讨论内容' * 40))
        runtime.complete_reply(task, session, '最新结论', turn_detail={})
        original = runtime.messages(session)
        checkpoints_at_hook = []

        async def fail(_):
            checkpoints_at_hook.append(len(runtime.context_checkpoints(session)))
            if failure == 'timeout':
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    return {'decision': 'block'}
            if failure == 'hook_cancel':
                raise asyncio.CancelledError
            raise RuntimeError('仅供测试的私有文本')

        slot = asyncio.Semaphore(1)
        service = RuntimeService(runtime, ImmediateAdapter, execution_slots=slot,
                                 hooks=RuntimeHooks({'before_compact': fail, 'after_compact': fail}))
        result = await asyncio.wait_for(getattr(service, method)(task), 2)
        assert result['changed']
        assert checkpoints_at_hook == [0, 1]
        assert runtime.messages(session) == original
        assert runtime.model_messages(session)[0] != original
        assert len(runtime.model_calls(task)) == (1 if method == 'summarize' else 0)
        error = {'timeout': 'TimeoutError', 'exception': 'RuntimeError', 'hook_cancel': 'CancelledError'}[failure]
        assert [event['detail'] for event in runtime.events(task) if event['type'] == 'runtime_hook_failed'] == [
            {'hook': 'before_compact', 'error': error}, {'hook': 'after_compact', 'error': error},
        ]
        assert not slot.locked()
        assert not service.is_compacting(task)
        await service.shutdown()

    asyncio.run(run())


def test_oversized_skill_invocation_creates_no_task_or_file(tmp_path):
    from personal_ai.persistence.database import StateConflict
    from personal_ai.skills.library import SkillLibrary

    async def run():
        library = SkillLibrary(Store(tmp_path / 'state.sqlite3'))
        source = tmp_path / 'skill'
        source.mkdir()
        (source / 'SKILL.md').write_text('$ARGUMENTS\n' * 200)
        version = library.install_local(source)['version']
        runtime = RuntimeStore(library.store)
        service = RuntimeService(runtime, ImmediateAdapter, permission_factory=PermissionBroker,
                                 policy_factory=PolicyReview, skill_resources=library.runtime_resources,
                                 skill_resolver=lambda scope, version: library.trial_document(version))
        with pytest.raises(StateConflict, match='超出 16 MiB'):
            await service.submit('甲' * 30_000, skill_scope='installed', skill_version=version, start_paused=True)
        with library.store.session() as db:
            assert db.execute('SELECT count(*) FROM runtime_tasks').fetchone()[0] == 0
        assert not (tmp_path / 'skill-invocations').exists()

    asyncio.run(run())


def test_desktop_outcome_claim_deduplicates_and_follows_committed_status(tmp_path):
    path = tmp_path / 'state.sqlite3'
    runtime = RuntimeStore(Store(path))
    task = runtime.create_task('后台任务', mode='interactive')
    session = runtime.create_session(task)
    runtime.complete_reply(task, session, '首次结果', turn_detail={})

    assert runtime.claim_desktop_outcome(task, session, 'completed')
    reopened = RuntimeStore(Store(path))
    assert not reopened.claim_desktop_outcome(task, session, 'completed')

    reopened.append_followup(task, '继续工作', max_turns=4)
    assert not reopened.claim_desktop_outcome(task, session, 'completed')
    reopened.complete_reply(task, session, '后续结果', turn_detail={})
    assert reopened.claim_desktop_outcome(task, session, 'completed')

    reopened.create_attempt(task)
    current = reopened.create_session(task)
    reopened.finish(task, current, 'cancelled', reason='cancelled')
    assert not reopened.claim_desktop_outcome(task, session, 'completed')
    assert not reopened.claim_desktop_outcome(task, current, 'cancelled')


def test_desktop_reminder_drops_record_resolved_after_pending_lookup(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('后台任务', mode='background')
    session = runtime.create_session(task)
    record = runtime.record_tool_call(task, session, ToolCall('call-1', 'write'),
                                      status='dispatched', side_effect='filesystem')
    assert runtime.reconcile_interrupted_tools(task, session)
    pending, = runtime.background_confirmations()
    assert pending['tool_record_id'] == record
    runtime.resolve_unknown_tool(task, 'succeeded', tool_record_id=record)
    assert not runtime.background_confirmations()
    assert runtime.claim_pending_desktop_reminders() == []
    assert all(event['type'] != 'desktop_reminder_queued' for event in runtime.events(task))


def test_background_weekly_diagnosis_provides_artifact_review_commands(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    service = RuntimeService(runtime, ImmediateAdapter)
    scope = str(tmp_path / 'weekly-inbox')

    async def run():
        handle = await service.submit('生成说明', mode='background', observation_scope=scope,
                                      skill_scope='weekly', project_key='灯塔')
        await service.wait(handle.task_id)
        artifact, = runtime.artifacts(handle.task_id)
        command = f'--source weekly runtime-review {handle.task_id} {artifact["id"]}'
        diagnosis = service.diagnose(handle.task_id, review_sources={scope: 'weekly'})
        assert f'{command} --allow-model-review --one-shot' in diagnosis['next_action']
        runtime.record_observation_review(handle.task_id, artifact['id'], scope, 'revise',
                                          model='test', findings=['核对来源'])
        diagnosis = service.diagnose(handle.task_id, review_sources={scope: 'weekly'})
        assert f'{command} --saved' in diagnosis['next_action']

    asyncio.run(run())


@pytest.mark.parametrize('has_unconfirmed_write', [False, True])
def test_legacy_web_interrupt_can_continue_only_without_unconfirmed_writes(tmp_path, has_unconfirmed_write):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(runtime, ImmediateAdapter)
        task = runtime.create_task('读网页')
        session = runtime.create_session(task)
        runtime.append_message(session, Message('user', '读网页'))
        if has_unconfirmed_write:
            runtime.record_tool_call(task, session, ToolCall('edit', 'write'), status='unknown', side_effect='filesystem')
        read = runtime.record_tool_call(task, session, ToolCall('fetch', 'web_fetch'),
                                        status='unknown', reason='harness_worker_disconnected', side_effect='none')
        assert runtime.reconcile_interrupted_tools(task, session)
        assert service.status(task)['interrupted_web_resume_available'] is not has_unconfirmed_write

        handle = await service.followup(task, '继续')
        if has_unconfirmed_write:
            assert handle is None
            assert runtime.pending_confirmation(task)['id'] == read
            return
        assert handle.session_id == session
        assert (await service.wait(task)).status == 'completed'
        assert runtime.tool_call_record(session, 'fetch')['status'] == 'cancelled'
        assert [m.content for m in runtime.messages(session) if m.role == 'user'] == ['读网页', '继续']

    asyncio.run(run())


def test_completed_reply_records_local_delivery_attempt(tmp_path):
    store = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task_id, session_id = store.create_submission('目标', '问题', system_messages=lambda _: ())
    artifact = store.complete_reply(task_id, session_id, '结果', turn_detail={'stop_reason': 'stop'})
    attempts = store.deliveries(task_id, artifact_id=artifact['id'])
    assert len(attempts) == 1
    assert attempts[0]['channel'] == 'local'
    assert attempts[0]['status'] == 'sent'
    assert attempts[0]['idempotency_key'] == f"runtime-message:{artifact['content_ref'].rsplit('//', 1)[1]}"


def test_artifact_lifecycle_and_delivery_summary(tmp_path):
    store = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task_id, session_id = store.create_submission('目标', '问题', system_messages=lambda _: ())
    artifact = store.record_artifact(task_id, session_id, kind='runtime_file', format='text/plain',
                                     content_ref='file:///tmp/result.txt', status='building')
    assert artifact['status'] == 'building'
    store.set_artifact_status(task_id, artifact['id'], 'ready')
    attempt = store.record_delivery(task_id, artifact['id'], channel='wechat', target='user',
                                    idempotency_key='test-wechat-1', status='sending')
    store.finish_delivery(attempt['id'], 'unknown', error_category='connection_lost', retry_allowed=True)
    summary = store.delivery_summary(task_id)
    assert summary[0]['channel_text'] == '微信'
    assert summary[0]['status_text'] == '暂时无法确认是否送达'
    assert summary[0]['artifact_status'] == 'ready'


def test_task_steps_resume_from_first_incomplete_checkpoint(tmp_path):
    store = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task_id, session_id = store.create_submission('目标', '问题', system_messages=lambda _: ())
    first = store.start_task_step(task_id, 'collect', '收集材料', step_order=1)
    store.complete_task_step(task_id, 'collect', checkpoint='sources:v1')
    store.start_task_step(task_id, 'compose', '生成产物', step_order=2, data_version='v1')
    plan = store.resume_plan(task_id)
    assert plan['status'] == 'resume_step'
    assert plan['next_step']['step_key'] == 'compose'
    assert plan['next_step']['checkpoint'] is None
    assert store.task_steps(task_id)[0]['id'] == first['id']


def test_failed_task_step_requires_review_before_retry(tmp_path):
    store = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task_id, _ = store.create_submission('目标', '问题', system_messages=lambda _: ())
    store.start_task_step(task_id, 'send', '发送结果', step_order=1)
    store.fail_task_step(task_id, 'send', failure_category='delivery_unknown',
                         next_action='wait_for_user_confirmation')
    plan = store.resume_plan(task_id)
    assert plan['status'] == 'wait_for_user_confirmation'
    assert plan['next_step']['failure_category'] == 'delivery_unknown'


def test_accept_artifact_updates_lifecycle_status(tmp_path):
    store = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task_id, session_id = store.create_submission('目标', '问题', system_messages=lambda _: ())
    artifact = store.complete_reply(task_id, session_id, '结果', turn_detail={'stop_reason': 'stop'})
    with store.store.session() as db:
        db.execute('UPDATE runtime_tasks SET status=\'completed\' WHERE id=?', (task_id,))
        db.execute('UPDATE runtime_sessions SET status=\'completed\' WHERE id=?', (session_id,))
    store.accept_artifact(task_id, artifact['id'])
    assert store.artifacts(task_id)[0]['status'] == 'accepted'


def test_newer_artifact_supersedes_older_ready_version(tmp_path):
    store = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task_id, session_id = store.create_submission('目标', '问题', system_messages=lambda _: ())
    first = store.record_artifact(task_id, session_id, kind='runtime_file', format='text/plain',
                                  content_ref='file:///tmp/result.txt', version=1)
    second = store.record_artifact(task_id, session_id, kind='runtime_file', format='text/plain',
                                   content_ref='file:///tmp/result.txt', version=2)
    rows = {item['id']: item for item in store.artifacts(task_id)}
    assert rows[first['id']]['status'] == 'superseded'
    assert rows[second['id']]['status'] == 'ready'


def test_delivery_summary_includes_artifact_location(tmp_path):
    store = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task_id, session_id = store.create_submission('目标', '问题', system_messages=lambda _: ())
    artifact = store.record_artifact(task_id, session_id, kind='runtime_file', format='text/plain',
                                     content_ref='file:///tmp/result.txt')
    store.record_delivery(task_id, artifact['id'], channel='local', target='/tmp/result.txt',
                          idempotency_key='local-location-1', status='sent')
    assert store.delivery_summary(task_id)[0]['artifact_location'] == '/tmp/result.txt'


def test_delivery_summary_keeps_only_latest_attempt_per_channel(tmp_path):
    store = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task_id, session_id = store.create_submission('目标', '问题', system_messages=lambda _: ())
    artifact = store.record_artifact(task_id, session_id, kind='runtime_file', format='text/plain', content_ref='file:///tmp/r')
    first = store.record_delivery(task_id, artifact['id'], channel='wechat', target='u', idempotency_key='retry-1', status='unknown')
    second = store.record_delivery(task_id, artifact['id'], channel='wechat', target='u', idempotency_key='retry-2', status='sent')
    summary = store.delivery_summary(task_id)
    assert len(summary) == 1 and summary[0]['id'] == second['id']
    assert len(store.deliveries(task_id)) == 2


def test_dispatched_file_tool_creates_building_artifact(tmp_path):
    from personal_ai.domain.calls import ToolCall
    store = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task_id, session_id = store.create_submission('目标', '问题', system_messages=lambda _: ())
    record = store.record_tool_call(task_id, session_id, ToolCall('c1', 'write', {'path': '/tmp/result.md'}),
                                    status='dispatched')
    artifacts = store.artifacts(task_id)
    assert record and len(artifacts) == 1
    assert artifacts[0]['status'] == 'building'
    assert artifacts[0]['content_ref'] == f'runtime-file-pending://{record}'


def test_delivery_retry_candidates_require_ready_artifact_and_permission(tmp_path):
    store = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task_id, session_id = store.create_submission('目标', '问题', system_messages=lambda _: ())
    ready = store.record_artifact(task_id, session_id, kind='runtime_file', format='text/plain', content_ref='file:///tmp/r')
    pending = store.record_artifact(task_id, session_id, kind='runtime_file', format='text/plain', content_ref='file:///tmp/p', version=2, status='building')
    store.record_delivery(task_id, ready['id'], channel='wechat', target='u', idempotency_key='retry-safe-1',
                          status='unknown', retry_allowed=True)
    store.record_delivery(task_id, pending['id'], channel='wechat', target='u', idempotency_key='retry-safe-2',
                          status='failed', retry_allowed=True)
    candidates = store.delivery_retry_candidates(task_id)
    assert [item['artifact_id'] for item in candidates] == [ready['id']]


def test_task_step_registration_is_idempotent_and_interruption_is_resumable(tmp_path):
    store = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task_id, _ = store.create_submission('目标', '问题', system_messages=lambda _: ())
    first = store.register_task_steps(task_id, [
        {'step_key': 'collect', 'title': '收集材料'},
        {'step_key': 'compose', 'title': '生成结果'},
        {'step_key': 'deliver', 'title': '交付结果'},
    ], data_version='v1')
    again = store.register_task_steps(task_id, ['collect', 'compose', 'deliver'], data_version='v1')
    assert [row['id'] for row in first] == [row['id'] for row in again]
    store.start_task_step(task_id, 'collect')
    assert store.recover_interrupted_steps(task_id) == 1
    plan = store.resume_plan(task_id)
    assert plan['status'] == 'resume_step'
    assert plan['next_step']['step_key'] == 'collect'
    assert plan['next_step']['failure_category'] == 'interrupted'


def test_task_step_invalidation_rebuilds_from_changed_input(tmp_path):
    store = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task_id, session_id = store.create_submission('目标', '问题', system_messages=lambda _: ())
    store.register_task_steps(task_id, ['collect', 'compose', 'deliver'], data_version='v1')
    store.start_task_step(task_id, 'collect', data_version='v1')
    store.complete_task_step(task_id, 'collect', data_version='v1')
    store.start_task_step(task_id, 'compose', data_version='v1')
    store.complete_task_step(task_id, 'compose', data_version='v1')
    changed = store.invalidate_task_steps(task_id, 'collect', data_version='v2')
    assert changed == 3
    plan = store.resume_plan(task_id)
    assert plan['status'] == 'rebuild_from_step'
    assert plan['next_step']['step_key'] == 'collect'
    assert all(row['status'] == 'superseded' for row in store.task_steps(task_id)[0:2])


def test_registering_existing_steps_does_not_reset_completed_state(tmp_path):
    store = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task_id, _ = store.create_submission('目标', '问题', system_messages=lambda _: ())
    store.register_task_steps(task_id, ['collect', 'compose'])
    store.start_task_step(task_id, 'collect')
    store.complete_task_step(task_id, 'collect')
    store.register_task_steps(task_id, ['collect', 'compose'])
    assert store.task_steps(task_id)[0]['status'] == 'completed'


def test_runtime_execution_updates_generic_step_progress(tmp_path):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
        service = RuntimeService(runtime, ImmediateAdapter)
        handle = await service.submit('执行一个简单任务')
        result = await service.wait(handle.task_id)
        return result, runtime.task_steps(handle.task_id)
    result, steps = asyncio.run(run())
    assert result.status == 'completed'
    assert [(step['step_key'], step['status']) for step in steps] == [
        ('prepare', 'completed'), ('execute', 'completed'),
        ('persist', 'completed'), ('deliver', 'completed'),
    ]

def test_activity_events_expose_only_user_safe_milestones(tmp_path):
    store = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    task_id, session_id = store.create_submission('目标', '问题', system_messages=lambda _: ())
    with store.store.session() as db:
        db.execute('BEGIN IMMEDIATE')
        store._event(db, task_id, session_id, 'task_started', {'secret': 'hidden'})
        store._event(db, task_id, session_id, 'model_reasoning', {'secret': 'should not appear'})
        store._event(db, task_id, session_id, 'artifact_written', {'artifact_id': 2})
    events = store.activity_events(task_id)
    assert [item['type'] for item in events] == ['task_created', 'task_started', 'artifact_written']
    assert all('secret' not in item for item in events)
