import asyncio
from datetime import datetime, timezone
from pathlib import Path

import pytest

from personal_ai.application.inbox_archive import InboxArchive
from personal_ai.capabilities.registry import ToolRegistry
from personal_ai.persistence.database import Store
from personal_ai.policy import PermissionBroker, PolicyReview
from personal_ai.runtime import ModelTurn, RuntimeService, RuntimeStore, ToolCall


def test_inbox_keeps_original_names_sources_and_deferred_state(tmp_path):
    root = tmp_path / 'inbox'
    root.mkdir()
    store = Store(tmp_path / 'state.sqlite3')
    inbox = InboxArchive(root, store)
    fixed = datetime(2026, 12, 12, tzinfo=timezone.utc)
    for source, contents in [('电脑', 'first'), ('微信', 'second'), ('微信', 'third')]:
        original = root / '需求.md'
        original.write_text(contents)
        inbox.receive(original, source=source, now=fixed)
        assert not original.exists()
    outside = tmp_path / 'outside.md'
    outside.write_text('outside')
    link = root / 'skip.md'
    link.symlink_to(outside)
    inbox.receive(link, now=fixed)
    items = inbox.list(None, query='需求.md')
    assert [Path(item['path']).name for item in items] == ['需求（微信） (2).md', '需求（微信）.md', '需求.md']
    assert [item['source'] for item in items] == ['微信', '微信', '电脑']
    assert [Path(item['path']).read_text() for item in items] == ['third', 'second', 'first']
    assert all(Path(item['path']).parent == root / '2026/12/12' and not item['tasks'] for item in items)
    inbox.defer([items[0]['id']])
    assert InboxArchive(root, store).list(None)[0]['deferred']
    assert link.is_symlink() and outside.read_text() == 'outside'


def test_project_and_plain_task_archives_and_inbox_attachment(tmp_path):
    async def run():
        inbox_root = tmp_path / 'inbox'
        inbox_root.mkdir()
        outputs = tmp_path / 'outputs'
        state = tmp_path / 'state'
        state.mkdir()
        store = Store(state / 'state.sqlite3')
        runtime = RuntimeStore(store)
        legacy = runtime.create_task('旧任务')
        inbox = InboxArchive(inbox_root, store)
        original = inbox_root / 'fixture.md'
        original.write_text('只读材料')
        inbox.receive(original)
        original = Path(inbox.list(runtime)[0]['path'])

        class Adapter:
            async def send(self, messages, tools):
                return ModelTurn(text='合成回复')

        service = RuntimeService(runtime, Adapter, permission_factory=PermissionBroker,
                                 policy_factory=lambda: PolicyReview(writable_roots=(tmp_path,)),
                                 project_archive_root=outputs, inbox_archive=inbox)
        assert runtime.delivery_directory(legacy, outputs / 'tasks') is None
        plain = await service.submit('整理原件', references=[str(original)], session_name='整理报告')
        await service.wait(plain.task_id)
        detail = service.status(plain.task_id)
        delivery = Path(detail['project_delivery_directory'])
        broker = runtime.permission_broker(plain.task_id)
        policy = await service._task_policy(runtime.task(plain.task_id), broker)
        write = ToolRegistry().get('write')
        assert broker.review(ToolCall('write', 'write', {'path': str(delivery / 'report.txt')}), write).allowed
        assert not broker.review(ToolCall('write', 'write', {'path': str(original)}), write).allowed
        assert not policy._write_path(original).allowed
        assert not policy._write_path(delivery.parent / '999/other.md').allowed
        folder = Path(detail['artifacts'][0]['archive_path']).parent
        runtime.rename_interactive(plain.task_id, '名字改过')
        await service.followup(plain.task_id, '补充')
        await service.wait(plain.task_id)
        assert folder.is_relative_to(outputs / 'tasks') and folder.name.endswith('整理报告')
        assert {Path(file).parent for file in runtime.project_archives(plain.task_id).values()} == {folder}

        folders = []
        for group in ('a', 'b'):
            project = tmp_path / group / 'project'
            project.mkdir(parents=True)
            task = await service.submit('项目报告', project_path=project, references=[str(original)],
                                        directory_trust=service.directory_identity(project))
            await service.wait(task.task_id)
            policy = await service._task_policy(runtime.task(task.task_id), runtime.permission_broker(task.task_id))
            assert policy._read({'path': str(original)}).allowed
            assert not policy._write_path(original).allowed
            result = Path(next(iter(runtime.project_archives(task.task_id).values())))
            folders.append(result.relative_to(outputs / 'projects').parts[0])
        assert folders == ['project', 'project (2)']
        item, = inbox.list(runtime)
        assert len(item['tasks']) == 3
        assert inbox.mentions('收件箱里的 fixture.md 处理完了吗？', runtime=runtime)[0]['items'] == [item]
        assert original.read_text() == '只读材料'

    asyncio.run(run())


def test_inbox_filters_old_material_before_paginating(tmp_path):
    root = tmp_path / 'inbox'
    root.mkdir()
    inbox = InboxArchive(root, Store(tmp_path / 'state.sqlite3'))
    for i in range(103):
        path = root / f'material-{i}.md'
        path.write_text('material')
        day = 9 if i < 2 else 12
        inbox.receive(path, source='电脑' if i != 1 else '微信', now=datetime(2026, 12, day, tzinfo=timezone.utc))
    page = inbox.list(None)
    assert len(page) == 100 and len(inbox.list(None, before=page[-1]['id'])) == 3
    result, = inbox.list(None, source='电脑', start='2026-12-09T00:00:00+00:00', end='2026-12-10T00:00:00+00:00')
    assert result['name'] == 'material-0.md'


@pytest.mark.parametrize('decision', ['retry', 'keep', 'separate', 'first_keep', 'first_separate'])
def test_delivery_preserves_manual_changes_and_retries_saved_draft(tmp_path, monkeypatch, decision):
    from personal_ai.application import runtime_service

    async def run():
        inbox_dir = tmp_path / 'inbox'
        inbox_dir.mkdir()
        storage = tmp_path / 'state'
        storage.mkdir()
        store = Store(storage / 'state.sqlite3')
        runtime = RuntimeStore(store)
        inbox = InboxArchive(inbox_dir, store)
        model_calls = 0

        class Adapter:
            async def send(self, messages, tools):
                nonlocal model_calls
                model_calls += 1
                return ModelTurn(text='结果')

        outputs = tmp_path / 'outputs'
        service = RuntimeService(runtime, Adapter, project_archive_root=outputs, inbox_archive=inbox)
        task_id = runtime.create_task('写报告并补上更多详尽说明。这里的长句不用于归档目录名')
        session_id = runtime.create_session(task_id)
        working = service._project_delivery_directory(task_id) / '周报.md'
        working.parent.mkdir(parents=True)

        def artifact(content, session=session_id):
            from hashlib import sha256
            from personal_ai.persistence.repositories.runtime import _now
            working.write_text(content)
            call = runtime.record_tool_call(task_id, session, ToolCall(f'write-{content}', 'write'), status='ok')
            with store.session() as db:
                item = runtime._record_artifact(db, task_id, session, 'runtime_file', 'text/markdown', f'test://{call}', 1, _now())
                raw = content.encode()
                db.execute('INSERT INTO runtime_file_snapshots VALUES (?,?,?,?,?)',
                           (item['id'], call, str(working), sha256(raw).hexdigest(), raw))
            return item['id']

        original = artifact('# 旧标题\n背景\n结论\n')
        runtime.complete_reply(task_id, session_id, '产物已生成', turn_detail={})
        service._archive_project_artifacts(task_id, None)
        published = Path(runtime.project_archives(task_id)[original])
        assert published.parent.name.endswith('-周报')
        published.write_text('# 旧标题\n背景\n结论\n用户补充\n')
        assert service._refresh_delivery_working_copies(task_id) == [str(working)]
        assert working.read_text() == published.read_text()
        draft = artifact('# 新标题\n背景\n结论\n用户补充\n')
        published.write_text('# 旧标题\n背景补充\n结论\n用户补充\n')
        service._archive_project_artifacts(task_id, None)
        assert published.read_text() == '# 新标题\n背景补充\n结论\n用户补充\n'
        assert runtime.project_archives(task_id)[draft] == str(published)

        service._refresh_delivery_working_copies(task_id)
        conflict = artifact('# 模型标题\n背景补充\n结论\n用户补充\n')
        published.write_text('# 用户标题\n背景补充\n结论\n用户补充\n')
        service._archive_project_artifacts(task_id, None)
        assert published.read_text().startswith('# 用户标题')
        failure, = service.status(task_id)['delivery_failures']
        assert failure['artifact_id'] == conflict and '同一处' in failure['reason']
        assert service.read_artifact(task_id, conflict)['content'].startswith('# 模型标题')
        if decision != 'retry':
            from personal_ai.persistence.database import StateConflict

            if decision.startswith('first_'):
                working = working.with_name('另一份.md')
                published = published.with_name(working.name)
                published.write_text('用户原有文件\n')
                conflict = artifact('模型新草稿\n')
                service._archive_project_artifacts(task_id, None)

            choice = decision.removeprefix('first_')
            current = published.read_text()
            difference = service.delivery_conflict(task_id, conflict)['diff']
            assert '-'+current.splitlines()[0] in difference
            expected = published.with_name(f'{published.stem}（草稿 {conflict}）{published.suffix}')
            if choice == 'separate':
                protected = tmp_path / 'must-not-change.txt'
                protected.write_text('protected')
                expected.symlink_to(protected)
                with pytest.raises(StateConflict):
                    service.delivery_conflict(task_id, conflict, decision=choice)
                assert expected.is_symlink() and protected.read_text() == 'protected'
                expected.unlink()
            result = service.delivery_conflict(task_id, conflict, decision=choice)
            assert Path(result['path']) == published
            assert working.read_text() == published.read_text() == current
            draft_content = service.read_artifact(task_id, conflict)['content']
            if choice == 'separate':
                assert Path(result['draft_path']).read_text() == draft_content
            else:
                assert result['draft_path'] is None
            with pytest.raises(StateConflict):
                service.delivery_conflict(task_id, conflict, decision=choice)
            service.retry_delivery(task_id)
            assert conflict not in {item['artifact_id'] for item in runtime.project_archive_failures(task_id)}
            service._refresh_delivery_working_copies(task_id)
            assert working.read_text() == current
            updated = artifact(current + '续办\n')
            service._archive_project_artifacts(task_id, None)
            assert service.read_published_artifact(task_id, updated)['content'] == current + '续办\n'
            assert model_calls == 0
            return

        published.write_text('# 新标题\n背景补充\n结论\n用户补充\n')

        write = runtime_service._write_atomic
        def save_error(*args, **kwargs):
            raise PermissionError('test')
        monkeypatch.setattr(runtime_service, '_write_atomic', save_error)
        assert service.retry_delivery(task_id)['delivery_failures'][0]['reason'] == 'PermissionError'
        monkeypatch.setattr(runtime_service, '_write_atomic', write)
        assert not service.retry_delivery(task_id).get('delivery_failures')
        assert published.read_text().startswith('# 模型标题') and model_calls == 0

    asyncio.run(run())


def test_inbox_filename_matching_keeps_inputs_and_excludes_output(tmp_path):
    from personal_ai.application.inbox_mentions import inbox_input_text

    root = tmp_path / 'inbox'
    root.mkdir()
    inbox = InboxArchive(root, Store(tmp_path / 'state.sqlite3'))
    for name, source in [('上周周报.md', '电脑'), ('项目 周报.md', '微信'), ('项目 周报.md', '电脑'),
                         ('周报.md', '电脑'), ('周报对比.md', '电脑')]:
        path = root / name
        path.write_text(source)
        inbox.receive(path, source=source)

    prompt = '帮我对比收件箱里的上周周报.md和本周周报.md，把差异写成周报对比.md'
    old, missing = inbox.mentions(inbox_input_text(prompt))
    assert [item['name'] for item in old['items']] == ['上周周报.md']
    assert missing == {'name': '本周周报.md', 'items': []}
    prompt = '生成「周报对比.md」再对比 Inbox 里的「项目 周报.md」和上周周报.md'
    named, old = inbox.mentions(inbox_input_text(prompt))
    assert len(named['items']) == 2 and old['name'] == '上周周报.md'
    named, = inbox.mentions('请总结收件箱里的项目 周报.md', source='微信')
    assert [item['source'] for item in named['items']] == ['微信']
    exact, = inbox.mentions(inbox_input_text('请把周报.md整理一下，总结成 report.txt。'))
    assert len(exact['items']) == 1
    missing, = inbox.mentions('请总结「未收周报.md」')
    assert missing == {'name': '未收周报.md', 'items': []}
    alias = Path(next(item['path'] for item in inbox.list(None) if '（' in item['path'])).name
    exact, = inbox.mentions(f'整理「{alias}」')
    assert len(exact['items']) == 1


def test_cli_inbox_status_and_same_name_receipt_dates(tmp_path, monkeypatch, capsys):
    from datetime import timedelta
    from personal_ai.interfaces.cli.chat import runtime_chat

    root = tmp_path / 'inbox'
    root.mkdir()
    inbox = InboxArchive(root, Store(tmp_path / 'state.sqlite3'))
    today = datetime.now().astimezone()
    for name, days in [('周报.md', 3), ('周报.md', 0), ('上周周报.md', 0)]:
        path = root / name
        path.write_text('合成材料')
        inbox.receive(path, now=today - timedelta(days=days))

    requests = []

    def api(path, *, method, body):
        assert (path, method) == ('/runtime/inbox/mentions', 'POST')
        result = inbox.mentions(**body)
        requests.append((body, result))
        return result

    inputs = iter(['收件箱里的周报.md 处理完了吗？', '总结昨天收到的周报.md',
                   '今天收到的周报.md 处理完了吗？', '收件箱里的上周周报.md 处理完了吗？', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(inputs))
    runtime_chat(api, unified_inbox=True)
    output = capsys.readouterr().out
    assert '昨天没有收到 周报.md' in output
    assert output.count('已收到，还未交办。') == 4
    assert [len(result[0]['items']) for _, result in requests] == [2, 0, 1, 1]
    assert requests[3][1][0]['name'] == '上周周报.md' and 'start' not in requests[3][0]
