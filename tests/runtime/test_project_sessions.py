import asyncio
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from personal_ai.application.project_git import project_git_evidence
from personal_ai.persistence.database import StateConflict, Store
from personal_ai.policy import PermissionBroker, PolicyReview
from personal_ai.runtime import ModelTurn, RuntimeService, RuntimeStore


def test_project_rules_are_confirmed_and_read_scope_stays_with_one_session(tmp_path):
    async def run():
        root = tmp_path / 'project'
        docs = root / 'docs'
        docs.mkdir(parents=True)
        (tmp_path / 'AGENTS.md').write_text('parent-rule', encoding='utf-8')
        rules = root / 'AGENTS.md'
        rules.write_text('project-v1', encoding='utf-8')
        allowed = docs / 'visible.md'
        allowed.write_text('visible', encoding='utf-8')
        outside = tmp_path / 'other.md'
        outside.write_text('outside', encoding='utf-8')
        escape = docs / 'linked.md'
        escape.symlink_to(outside)
        seen = []
        started = asyncio.Event()
        finish = asyncio.Event()

        class Adapter:
            async def send(self, messages, tools):
                seen.append('\n'.join(message.content for message in messages))
                if len(seen) == 1:
                    started.set()
                    await finish.wait()
                return ModelTurn(text='进度结论')

        state = tmp_path / 'state'
        state.mkdir()
        store = RuntimeStore(Store(state / 'state.sqlite3'))
        service = RuntimeService(store, Adapter, permission_factory=PermissionBroker,
                                 policy_factory=PolicyReview, project_archive_root=tmp_path / 'outputs')
        with pytest.raises(StateConflict, match='请先确认'):
            await service.submit('第一次', project_path=root)
        revision = service.project_rule_preview(root)['revision']
        first = await service.submit('第一次', project_path=root, project_rules_choice=revision)
        await asyncio.wait_for(started.wait(), timeout=5)
        rules.write_text('project-v2', encoding='utf-8')
        running_context = '\n'.join(message.content for message in store.model_messages(first.session_id)[0])
        assert 'project-v1' in running_context and 'project-v2' not in running_context
        finish.set()
        await service.wait(first.task_id)
        assert 'project-v1' in seen[-1] and 'parent-rule' not in seen[-1]
        delivery = Path(service.status(first.task_id)['project_delivery_directory'])
        policy = await service._task_policy(store.task(first.task_id), store.permission_broker(first.task_id))
        assert policy._write_path(delivery / 'report.csv').allowed
        assert not policy._write_path(root / 'report.csv').allowed
        assert not policy._write_path(state / 'credentials.txt').allowed

        with pytest.raises(StateConflict, match='请先确认'):
            await service.followup(first.task_id, '续办', project_rules_choice=revision)
        assert service.remember_project_reads(first.task_id, ['docs']) == [str(docs)]
        with pytest.raises(StateConflict, match='项目绑定目录'):
            service.remember_project_reads(first.task_id, [str(escape)])
        with pytest.raises(StateConflict, match='材料引用'):
            await service.followup(first.task_id, '越界引用', references=[str(escape)], project_rules_choice='keep')
        await service.followup(first.task_id, '续办', project_rules_choice='keep')
        await service.wait(first.task_id)
        assert 'project-v1' in seen[-1] and 'project-v2' not in seen[-1]
        assert store.permission_broker(first.task_id).read_roots == {str(docs)}

        changed = service.project_rule_preview(root, task_id=first.task_id)
        second = await service.submit('第二件事', project_path=root, project_rules_choice=changed['revision'])
        await service.wait(second.task_id)
        assert 'project-v2' in seen[-1] and 'project-v1' not in seen[-1]
        assert not store.project_read_roots(second.task_id)
        assert not store.permission_broker(second.task_id).read_roots
        service.forget_project_reads(first.task_id)
        assert not store.project_read_roots(first.task_id)
        assert 'document.read' not in store.permission_broker(first.task_id).capabilities
        assert Path(next(iter(store.project_archives(first.task_id).values()))).is_file()
        assert {briefing['task_id'] for briefing in store.project_briefings()} == {first.task_id, second.task_id}

    asyncio.run(run())


def test_project_schedule_preserves_session_and_skips_stale_or_revoked_work(tmp_path):
    async def run():
        root = tmp_path / 'project'
        root.mkdir()
        rules = root / 'AGENTS.md'
        calls = []

        class Adapter:
            async def send(self, messages, tools):
                calls.append(messages[-1].content)
                return ModelTurn(text='进度简报')

        store = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(store, Adapter, permission_factory=PermissionBroker)
        handle = await service.submit('跟进项目进度', project_path=root)
        await service.wait(handle.task_id)
        assert store.project_schedule(handle.task_id) is None
        store.set_project_schedule(handle.task_id, interval_seconds=20, due_at=100, repetitions=4)
        validate = lambda selection: None
        await service.dispatch_project_schedules(99, validate_model=validate)
        assert len(calls) == 1
        await service.dispatch_project_schedules(100, validate_model=validate)
        await service.wait(handle.task_id)
        await service.dispatch_project_schedules(100, validate_model=validate)
        assert len(calls) == 2
        assert {artifact['session_id'] for artifact in store.artifacts(handle.task_id)} == {handle.session_id}
        rules.write_text('new rules', encoding='utf-8')
        await service.dispatch_project_schedules(120, validate_model=validate)
        rules.unlink()
        revoked = PermissionBroker('revoked', frozenset({'document.read'}), datetime.now(timezone.utc) + timedelta(minutes=5))
        store.set_permission(handle.task_id, revoked)
        await service.dispatch_project_schedules(140, validate_model=validate)
        await service.dispatch_project_schedules(200, validate_model=validate)
        assert store.project_schedule(handle.task_id)['remaining'] == 0
        assert len(calls) == 2
        events = [event for event in store.events(handle.task_id) if event['type'] == 'project_schedule_skipped']
        assert [event['detail']['reason'] for event in events] == [
            'confirmation_or_configuration', 'confirmation_or_configuration', 'outside_window']

    asyncio.run(run())


def test_git_evidence_reports_only_the_selected_path(tmp_path):
    def git(*args):
        subprocess.run(['git', '-C', str(tmp_path), *args], check=True, capture_output=True)

    git('init', '-q')
    target = tmp_path / 'included.txt'
    excluded = tmp_path / 'excluded.txt'
    target.write_text('approved base\n', encoding='utf-8')
    excluded.write_text('excluded base\n', encoding='utf-8')
    git('add', '--', target.name, excluded.name)
    git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'committed progress')
    target.write_text('approved staged\n', encoding='utf-8')
    git('add', '--', target.name)
    target.write_text('approved unstaged\n', encoding='utf-8')
    excluded.write_text('excluded change\n', encoding='utf-8')
    result = asyncio.run(project_git_evidence(tmp_path, [target]))
    assert all(value in result for value in ('committed progress', '+approved staged', '+approved unstaged'))
    assert 'excluded' not in result


@pytest.mark.parametrize('delivery', ['partial', 'blocked'])
def test_unattended_trusted_project_keeps_work_after_a_denial(tmp_path, delivery):
    from personal_ai.runtime.contracts import ToolCall, ToolResult

    async def run():
        root = tmp_path / 'project'
        root.mkdir()
        state = tmp_path / 'state'
        state.mkdir()
        rules = root / 'AGENTS.md'
        rules.write_text('项目规则一')
        source = root / 'source.txt'
        source.write_text('合成项目材料')
        outside = tmp_path / 'outside.txt'
        outside.write_text('项目外的合成材料')
        (root / 'link.txt').symlink_to(outside)
        (root / '.env').write_text('合成敏感材料')
        reached = []
        prompts = []
        finished = '项目简报已完成，跳过外部材料。' if delivery == 'partial' else '任务受阻，关键文件不能读取。'

        class Adapter:
            async def send(self, messages, tools):
                prompts.append('\n'.join(message.content for message in messages))
                if len(prompts) == 1:
                    return ModelTurn(tool_calls=(
                        ToolCall('external', 'read', {'path': str(root / 'link.txt')}),
                        ToolCall('sensitive', 'read', {'path': str(root / '.env')}),
                        ToolCall('allowed', 'read', {'path': str(source)}),
                    ))
                return ModelTurn(text=finished)

        class Gateway:
            async def execute(self, call, binding):
                reached.append(call.id)
                return ToolResult('ok', '已读取合成材料')

        store = RuntimeStore(Store(state / 'state.sqlite3'))
        service = RuntimeService(store, Adapter, gateway_factory=Gateway, permission_factory=PermissionBroker,
                                 policy_factory=PolicyReview)
        first = service.directory_trust(root, 'always')
        assert first['trusted']
        store.project_permission_mode('unattended')
        handle = await service.submit('检查项目材料', project_path=root, directory_trust='saved')
        result = await service.wait(handle.task_id)
        assert reached == ['allowed']
        assert result.status == ('completed' if delivery == 'partial' else 'blocked')
        records = store.tool_calls(handle.task_id)
        assert [(row['status'], row['reason']) for row in records[:2]] == [
            ('denied', 'path_outside_trusted_project'), ('denied', 'protected_project_path'),
        ]
        assert '项目规则一' in prompts[0]
        if delivery == 'partial':
            assert '无人值守权限记录' in service.status(handle.task_id)['result']
            assert finished in store.project_briefings()[0]['summary']
        else:
            status = service.status(handle.task_id)
            assert not status.get('pending_initial_authorization')
            assert '无人值守权限记录' in status['unattended_report']
            assert not store.has_active_tasks()
            assert not store.artifacts(handle.task_id)
        rules.write_text('项目规则二')
        store.project_permission_mode('interactive')
        followup = await service.followup(handle.task_id, '继续', directory_trust='saved')
        assert followup.project_rules_updated
        await service.wait(handle.task_id)
        assert '项目规则二' in prompts[-1]
        assert not store.project_round_access(handle.task_id)['unattended']
        assert service.directory_trust(root)['trusted']
        service.directory_trust(root, 'revoke')
        with pytest.raises(StateConflict, match='信任已变化'):
            await service.submit('继续', project_path=root, directory_trust='saved')
        once = await service.submit('只授权这次', project_path=root, directory_trust=first['identity'])
        await service.wait(once.task_id)
        assert not service.directory_trust(root)['trusted']
        assert not service._restore_project_permission(PermissionBroker(), once.task_id).project_access()

    asyncio.run(run())
