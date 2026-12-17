import asyncio

import pytest

from personal_ai.application.project_work import ProjectWork
from personal_ai.application.task_decisions import TaskDecisions
from personal_ai.persistence.database import StateConflict, Store
from personal_ai.policy import PermissionBroker, PolicyReview
from personal_ai.runtime import ModelTurn, RuntimeService, RuntimeStore


@pytest.fixture
def project(tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    state = tmp_path / 'state'
    state.mkdir()
    calls = []

    class Adapter:
        async def send(self, messages, tools):
            calls.append(messages[-1].content)
            return ModelTurn(text='【结案简报】留档' if '指定记录明确收口' in calls[-1] else '跟进简报')

    def reopen():
        return RuntimeService(RuntimeStore(Store(state / 'state.sqlite3')), Adapter, max_turns=20,
                              permission_factory=PermissionBroker, policy_factory=PolicyReview)

    return root, calls, reopen


async def tick(service, task, now):
    await service.dispatch_project_schedules(now, validate_model=lambda _: None)
    if service.runtime.task(task)['status'] == 'running':
        await service.wait(task)


def test_watch_merges_changes_and_missed_windows_and_skips_unchanged_after_restart(project):
    root, calls, reopen = project

    async def run():
        plan, log = root / '计划.md', root / '验收.md'
        plan.write_text('初稿')
        log.write_text('尚未验收')
        service = reopen()
        handle = await service.submit('核对进展', project_path=root, references=[str(plan), str(log)])
        task = handle.task_id
        await service.wait(task)
        service.runtime.set_project_schedule(task, due_at=100, interval_seconds=10, repetitions=8,
                                             watch_files=[plan.name, log.name])
        await tick(service, task, 100)
        assert len(calls) == 2 and '首次检查' in calls[-1]
        await service.shutdown()
        service = reopen()
        (root / '未选.md').write_text('不触发')
        await tick(service, task, 110)
        assert len(calls) == 2
        plan.write_text('已合并')
        log.write_text('已验收')
        await tick(service, task, 145)
        assert len(calls) == 3 and '计划.md' in calls[-1] and '验收.md' in calls[-1]
        assert service.runtime.project_schedule(task)['remaining'] == 3
        await tick(service, task, 145)
        await tick(service, task, 150)
        assert len(calls) == 3
        events = service.runtime.events(task)
        checks = [e['detail'] for e in events if e['type'] == 'project_watch_started']
        assert [item['count'] for item in checks] == [1, 3]
        assert '初稿' not in str(checks) and '已验收' not in str(checks)
        assert {a['session_id'] for a in service.runtime.artifacts(task)} == {handle.session_id}

    asyncio.run(run())


def test_block_is_deduplicated_until_recovery_and_cancel(project):
    root, calls, reopen = project

    async def run():
        path = root / 'plan.md'
        path.write_text('已授权')
        service = reopen()
        task = (await service.submit('核对进展', project_path=root, references=[str(path)])).task_id
        await service.wait(task)
        service.runtime.set_project_schedule(task, due_at=100, interval_seconds=10, repetitions=6,
                                             watch_files=[path.name])
        await tick(service, task, 100)
        path.unlink()
        path.symlink_to(root.parent / 'outside.md')
        (root.parent / 'outside.md').write_text('范围之外')
        await tick(service, task, 110)
        service = reopen()
        await tick(service, task, 120)
        assert len(calls) == 2
        alerts = TaskDecisions(service).pending()
        assert [i['type'] for i in alerts] == ['runtime_watch']
        assert [e['type'] for e in service.runtime.events(task)].count('project_watch_blocked') == 1
        path.unlink()
        path.write_text('已授权')
        await tick(service, task, 130)
        assert not TaskDecisions(service).pending()
        assert len(calls) == 2
        path.unlink()
        await tick(service, task, 140)
        assert [e['type'] for e in service.runtime.events(task)].count('project_watch_blocked') == 2
        service.runtime.remove_project_schedule(task)
        assert not TaskDecisions(service).pending()

    asyncio.run(run())


@pytest.mark.parametrize('bad', ['../secret', '/etc/hosts', '.env', '.git/config', 'a/../b', 'a\nb', ''])
def test_watch_rejects_unsafe_paths_before_saving(project, bad):
    root, _, reopen = project
    runtime = reopen().runtime
    task, _ = runtime.create_submission('项目', '进度', project_directory=str(root), system_messages=lambda _: ())
    with pytest.raises(StateConflict):
        ProjectWork(runtime, root).set_schedule(task, interval_seconds=20, repetitions=2,
                                                validate_model=lambda _: None, watch_files=[bad])
    assert runtime.project_schedule(task) is None


def test_project_changes_merge_into_one_notice_and_ignore_existing_blockers(project):
    from personal_ai.persistence.repositories.project_watch import claim_notices

    root, calls, reopen = project

    async def run():
        service = reopen()
        runtime = service.runtime
        task = (await service.submit('跟进项目', project_path=root)).task_id
        await service.wait(task)

        def blocked():
            number, session = runtime.create_submission('工作项', '进展', project_directory=str(root),
                                                        system_messages=lambda _: ())
            runtime.finish(number, session, 'blocked', reason='test')
            return number

        blocked()
        runtime.set_project_schedule(task, due_at=100, interval_seconds=10, repetitions=5, watch_files=[])
        await tick(service, task, 100)
        assert not claim_notices(runtime)
        assert not runtime.claim_desktop_outcome(task, runtime.latest_session(task)['id'], 'completed')
        items = {blocked(), blocked()}
        await tick(service, task, 110)
        assert claim_notices(runtime) == [{'task_id': task, 'status': 'project_watch_changed'}]
        changes, = [event['detail']['changes'] for event in runtime.events(task)
                    if event['type'] == 'project_watch_changed']
        assert {item['id'] for item in changes} == items
        service = reopen()
        await tick(service, task, 120)
        assert not claim_notices(service.runtime)
        assert len(calls) == 3

    asyncio.run(run())


def test_cancel_during_probe_does_not_dispatch(project, monkeypatch):
    from personal_ai.application.project_followup import ProjectFollowup

    root, calls, reopen = project

    async def run():
        service = reopen()
        task = (await service.submit('跟进项目', project_path=root)).task_id
        await service.wait(task)
        service.runtime.set_project_schedule(task, due_at=100, interval_seconds=10, repetitions=3, watch_files=[])
        snapshot = ProjectFollowup.snapshot

        async def cancel(*args):
            result = await snapshot(*args)
            service.runtime.remove_project_schedule(task)
            return result

        monkeypatch.setattr(ProjectFollowup, 'snapshot', cancel)
        await tick(service, task, 100)
        assert service.runtime.project_schedule(task) is None
        assert len(calls) == 1

    asyncio.run(run())


def test_cli_watch_requires_confirmation_and_preserves_filename(monkeypatch, capsys):
    from personal_ai.interfaces.cli.chat import runtime_chat

    command = '/periodic watch 1800 6 "验收 日志.md" plan.md'
    inputs = iter([command, 'n', command, 'y', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    requests = []

    def api(path, **kwargs):
        if path == '/runtime/tasks/7/project-schedule':
            requests.append(kwargs)
            return {'due_at': 1800, 'remaining': 6, 'watch_files': kwargs['body']['watch_files']}
        if path.startswith('/runtime/tasks/7'):
            return {'id': 7, 'mode': 'interactive', 'status': 'completed', 'project_directory': '/project', 'artifacts': [], 'result': '已完成'}
        return {}

    runtime_chat(api, task_id=7, workspace_chat=True)
    assert requests == [{'method': 'PUT', 'body': {'interval_seconds': 1800, 'repetitions': 6,
                         'confirmed': True, 'watch_files': ['验收 日志.md', 'plan.md']}}]
    assert '按变化跟进' in capsys.readouterr().out


def test_natural_plan_lifecycle(project):
    from personal_ai.application.project_followup import ProjectFollowup
    from personal_ai.persistence.repositories.project_watch import watches, control, claim_notices
    root, calls, reopen = project

    async def run():
        service = reopen()
        runtime = service.runtime
        f = root / '验收.md'
        f.write_text('待验收')
        args = (root, '验收', [f.name], 30, 12, 'important', None, service.directory_identity(root))
        handle = await ProjectFollowup(service).start(*args)
        task = handle['task_id']
        await service.wait(task)
        assert (await ProjectFollowup(service).start(*args))['existing']
        assert len(calls) == 1 and '首次检查' in calls[0]
        first, = watches(runtime)
        now = first['due_at']
        await tick(service, task, now)
        assert len(calls) == 1
        control(runtime, task, first['version'], 'pause', now)
        with pytest.raises(StateConflict):
            control(runtime, task, first['version'], 'cancel', now)
        f.write_text('已提交')
        await service.shutdown()
        service = reopen()
        runtime = service.runtime
        await tick(service, task, now + 90)
        assert len(calls) == 1
        def update(action, **kwargs):
            control(runtime, task, watches(runtime)[0]['version'], action, now + 91, **kwargs)
        update('resume')
        await tick(service, task, now + 91)
        assert len(calls) == 2 and '对比上次' in calls[-1]
        assert not claim_notices(runtime)
        update('interval', interval=120)
        update('correct', correction='尚未验收')
        await tick(service, task, now + 92)
        assert len(calls) == 3 and '尚未验收' in calls[-1]
        update('close')
        await tick(service, task, now + 93)
        assert len(calls) == 4 and '结案' in calls[-1]
        assert watches(runtime)[0]['remaining'] == 0
        assert claim_notices(runtime)[0]['summary'] == '已结案'
        update('cancel')
        assert watches(runtime) == []
    asyncio.run(run())


def test_watch_ignores_idle_and_offline_limits_and_revoke(project):
    from personal_ai.application.project_followup import ProjectFollowup
    from personal_ai.persistence.repositories.project_watch import watches, claim_notices
    root, calls, reopen = project

    async def run():
        service = reopen()
        identity = service.directory_trust(root, 'always')['identity']
        file = root / '验收.md'
        file.write_text('待验收')
        handle = await ProjectFollowup(service).start(root, '验收', [file.name], 30, 3, 'important', None, identity, count_checks=False)
        task = handle['task_id']
        await service.wait(task)
        plan = lambda: watches(service.runtime)[0]
        now = plan()['due_at'] + 86400
        file.write_text('  待验收\n\n')
        await tick(service, task, now)
        assert len(calls) == 1 and plan()['remaining'] == 2 and plan()['due_at'] > now
        file.write_text('通过')
        await tick(service, task, now + 86400)
        assert len(calls) == 2 and plan()['remaining'] == 1 and plan()['due_at'] > now + 86400
        service.directory_trust(root, 'revoke')
        file.write_text('变化')
        await tick(service, task, plan()['due_at'])
        assert len(calls) == 2 and plan()['remaining'] == 1 and plan()['reason']
        assert claim_notices(service.runtime)[0]['status'] == 'project_watch_blocked'
        await tick(service, task, plan()['due_at'])
        assert not claim_notices(service.runtime)
    asyncio.run(run())


def test_progress_only_offers_once(project):
    from personal_ai.persistence.repositories.project_watch import claim_notices
    root, calls, reopen = project
    async def run():
        service = reopen()
        for i in range(3):
            handle = await service.submit('跟进当前目录的项目进度', project_path=root, project_progress=True)
            await service.wait(handle.task_id)
            assert not claim_notices(service.runtime)
            notices = claim_notices(service.runtime, foreground=True)
            assert [n['status'] for n in notices] == (['watch_suggested'] if i == 1 else [])
        assert not service.runtime.due_project_schedules(1e12)
    asyncio.run(run())


def test_watch_tasks_only(project):
    from personal_ai.application.project_followup import ProjectFollowup
    from personal_ai.persistence.repositories.project_watch import watches
    root, calls, reopen = project
    async def run():
        service = reopen()
        handle = await ProjectFollowup(service).start(root, '整个项目', [], 30, 3, 'important', None, service.directory_identity(root), count_checks=False)
        await service.wait(handle['task_id'])
        assert len(calls) == 1
        plan, = watches(service.runtime)
        await tick(service, handle['task_id'], plan['due_at'])
        assert len(calls) == 1 and watches(service.runtime)[0]['remaining'] == 2
    asyncio.run(run())


def test_watch_exact_close_record(project):
    from personal_ai.application.project_followup import ProjectFollowup
    from personal_ai.persistence.repositories.project_watch import watches, claim_notices
    root, calls, reopen = project
    async def run():
        service = reopen()
        record = root / '记录.md'
        record.write_text('上一期已收口')
        handle = await ProjectFollowup(service).start(root, '本期', [record.name], 30, 6, 'important', None, service.directory_identity(root), count_checks=False)
        await service.wait(handle['task_id'])
        plan, = watches(service.runtime)
        assert plan['remaining'] == 5
        record.write_text('验收凭据 A-18\n本期已收口。')
        await tick(service, handle['task_id'], plan['due_at'])
        assert watches(service.runtime)[0]['remaining'] == 0
        assert claim_notices(service.runtime)[0]['summary'] == '已结案'
        assert not claim_notices(service.runtime)
        await tick(service, handle['task_id'], plan['due_at']+90)
        assert len(calls)==2
    asyncio.run(run())
