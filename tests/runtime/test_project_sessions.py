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
