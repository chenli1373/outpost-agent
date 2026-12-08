import base64
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import os
from zipfile import ZipFile

import pytest

from personal_ai.artifacts import export_runtime_artifact
from personal_ai.artifacts import script_outputs
from personal_ai.domain.calls import ToolCall
from personal_ai.persistence.database import Store
from personal_ai.persistence.repositories.runtime import RuntimeStore
from personal_ai.policy import PermissionBroker


def test_bundle_preserves_nested_binary_and_large_html(tmp_path):
    delivery = tmp_path / 'deliverables'
    (delivery / 'images').mkdir(parents=True)
    files = {'report.html': b'<html>' + b'A' * 300_000 + b'</html>', 'images/plot.png': b'\x89PNG\r\n\xff\0'}
    for name, raw in files.items():
        (delivery / name).write_bytes(raw)
    raw, manifest, error = script_outputs.capture_script_outputs(delivery)
    assert error is None
    assert {item['path']: item['sha256'] for item in manifest} == {
        name: sha256(value).hexdigest() for name, value in files.items()}
    with ZipFile(BytesIO(raw)) as archive:
        assert {name: archive.read(name) for name in archive.namelist()} == files
    assert script_outputs.capture_script_outputs(delivery)[0] == raw


@pytest.mark.parametrize('case,reason', [
    ('symlink', 'script_output_not_regular'), ('directory_link', 'script_output_not_regular'),
    ('hardlink', 'script_output_not_regular'), ('fifo', 'script_output_not_regular'),
    ('root_link', 'script_output_unreadable'), ('parent_link', 'script_output_unreadable'),
    ('name', 'script_output_invalid_name'), ('missing', 'script_output_unreadable'),
    ('relative', 'script_output_invalid_path'),
])
def test_unsafe_bundle_never_keeps_partial_files(tmp_path, case, reason):
    delivery = tmp_path / 'deliverables'
    delivery.mkdir()
    (delivery / 'a.txt').write_bytes(b'valid file captured first')
    private = tmp_path / 'private'
    private.write_bytes(b'not authorized')
    target = delivery / 'z'
    if case == 'symlink':
        target.symlink_to(private)
    elif case == 'directory_link':
        target.symlink_to(tmp_path, target_is_directory=True)
    elif case == 'hardlink':
        os.link(private, target)
    elif case == 'fifo':
        os.mkfifo(target)
    elif case == 'root_link':
        actual = delivery.with_name('actual')
        delivery.rename(actual)
        delivery.symlink_to(actual, target_is_directory=True)
    elif case == 'parent_link':
        alias = tmp_path / 'alias'
        alias.symlink_to(tmp_path, target_is_directory=True)
        delivery = alias / 'deliverables'
    elif case == 'name':
        (delivery / 'z\\escape').write_text('bad name')
    elif case == 'missing':
        delivery = tmp_path / 'missing'
    elif case == 'relative':
        delivery = delivery.relative_to(tmp_path)
    assert script_outputs.capture_script_outputs(delivery) == (None, [], reason)


@pytest.mark.parametrize('constant,limit,reason', [
    ('SCRIPT_OUTPUT_BYTES', 4, 'script_output_byte_limit'),
    ('SCRIPT_OUTPUT_FILES', 1, 'script_output_file_limit'),
    ('SCRIPT_OUTPUT_ENTRIES', 1, 'script_output_entry_limit'),
    ('SCRIPT_OUTPUT_DEPTH', 0, 'script_output_depth_limit'),
])
def test_bundle_limits_are_atomic(tmp_path, monkeypatch, constant, limit, reason):
    (tmp_path / 'a').write_bytes(b'1234')
    (tmp_path / 'sub').mkdir()
    (tmp_path / 'sub/b').write_bytes(b'5678')
    monkeypatch.setattr(script_outputs, constant, limit)
    assert script_outputs.capture_script_outputs(tmp_path) == (None, [], reason)


def test_empty_bundle_is_not_an_artifact(tmp_path):
    assert script_outputs.capture_script_outputs(tmp_path) == (None, [], None)


@pytest.fixture
def script_task(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('生成带图片的网页', skill_version='installed-test')
    session = runtime.create_session(task)
    permission = PermissionBroker()
    permission.authorize({'shell.command'}, expires_at=datetime.max.replace(tzinfo=timezone.utc), skill_scripts=True)
    runtime.set_permission(task, permission)
    call = runtime.record_tool_call(task, session, ToolCall('script-1', 'bash', {'command': 'node report.mjs'}),
                                    status='dispatched', side_effect='filesystem')
    delivery = tmp_path / 'deliverables'
    delivery.mkdir()
    (delivery / 'report.html').write_bytes(b'<html>original\r\n</html>')
    return runtime, task, session, permission, call, delivery


def test_script_snapshot_survives_changes_reopen_and_exports_without_overwrite(script_task, tmp_path):
    runtime, task, session, _, call, delivery = script_task
    original = (delivery / 'report.html').read_bytes()
    runtime.finish_tool_call(call, status='ok', script_output_root=delivery)
    artifact, = runtime.artifacts(task)
    assert artifact['kind'] == 'runtime_script_bundle'
    assert artifact['skill_version'] == 'installed-test'
    frozen = runtime.read_artifact(task, artifact['id'])
    (delivery / 'report.html').write_text('later version')
    runtime.finish_tool_call(call, status='ok', script_output_root=delivery)
    assert runtime.read_artifact(task, artifact['id']) == frozen
    assert RuntimeStore(runtime.store).read_artifact(task, artifact['id']) == frozen
    assert len(runtime.artifacts(task)) == 1
    exported = export_runtime_artifact(frozen, tmp_path / 'export')
    with ZipFile(exported) as archive:
        assert archive.read('report.html') == original
    with pytest.raises(FileExistsError):
        export_runtime_artifact(frozen, tmp_path / 'export')
    assert exported.read_bytes() == base64.b64decode(frozen['archive_base64'])
    with pytest.raises(KeyError):
        runtime.read_artifact(task + 1, artifact['id'])
    with pytest.raises(ValueError, match='摘要不匹配'):
        export_runtime_artifact(frozen | {'archive_base64': base64.b64encode(b'wrong').decode()}, tmp_path / 'corrupt')
    assert not (tmp_path / 'corrupt').exists()


@pytest.mark.parametrize('case', ['failed', 'cancelled', 'unknown', 'revoked', 'expired', 'no_script', 'no_shell', 'symlink'])
def test_unverified_script_does_not_create_snapshot(script_task, tmp_path, case):
    runtime, task, session, permission, call, delivery = script_task
    if case == 'revoked':
        permission.revoke()
    elif case == 'expired':
        permission.expires_at = datetime(2000, 1, 1, tzinfo=timezone.utc)
    elif case == 'no_script':
        permission.skill_scripts = False
    elif case == 'no_shell':
        permission.capabilities = frozenset()
    elif case == 'symlink':
        (delivery / 'escape').symlink_to(tmp_path / 'state.sqlite3')
    runtime.set_permission(task, permission)
    runtime.finish_tool_call(call, status=case if case in {'failed', 'cancelled', 'unknown'} else 'ok',
                             script_output_root=delivery)
    assert runtime.artifacts(task) == []
    if case not in {'failed', 'cancelled', 'unknown'}:
        event, = [item for item in runtime.events(task) if item['type'] == 'artifact_capture_failed']
        assert event['detail']['reason'] == ('script_output_not_regular' if case == 'symlink'
                                            else 'script_output_permission_inactive')


def test_script_bundle_http_and_cli_export(script_task, tmp_path, monkeypatch, capsys):
    import json
    import sys
    from fastapi.testclient import TestClient
    from personal_ai import __main__ as cli
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.runtime import RuntimeService

    runtime, task, session, _, call, delivery = script_task
    runtime.finish_tool_call(call, status='ok', script_output_root=delivery)
    artifact, = runtime.artifacts(task)
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    service = RuntimeService(runtime, lambda: pytest.fail('导出不能派发模型'))
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service),
                    headers={'Authorization': 'Bearer test-token'}) as client:
        route = f"/runtime/tasks/{task}/artifacts/{artifact['id']}"
        response = client.get(route)
        assert response.status_code == 200
        payload = response.json()
        assert payload['files'][0]['path'] == 'report.html'
        assert client.get(f"/runtime/tasks/{task + 1}/artifacts/{artifact['id']}").status_code == 404
    (tmp_path / 'api.token').write_text('test-token')
    class Opener:
        def open(self, request, *, timeout):
            assert request.full_url.endswith(route)
            return BytesIO(json.dumps(payload).encode())
    monkeypatch.setattr(cli.request, 'build_opener', lambda _: Opener())
    monkeypatch.setattr(sys, 'argv', ['personal-ai', '--state', str(tmp_path), 'runtime-export',
        str(task), str(artifact['id']), '--destination', str(tmp_path / 'delivery')])
    cli.main()
    from pathlib import Path
    exported = Path(json.loads(capsys.readouterr().out)['output'])
    assert exported.read_bytes() == base64.b64decode(payload['archive_base64'])


def test_script_environment_commits_with_dispatch_and_never_backfills_old_calls(script_task):
    runtime, task, session, _, old_call, _ = script_task
    assert runtime.script_execution_environment(task, old_call) is None
    evidence = {'digest': 'fixture', 'manifest': {'executables': {'node': {'sha256': 'fixture'}}}}
    record = runtime.record_tool_call(task, session, ToolCall('with-environment', 'bash', {}),
                                     status='dispatched', script_environment=evidence)
    assert runtime.script_execution_environment(task, record) == evidence
    assert runtime.script_execution_environment(task + 1, record) is None
    runtime.finish_tool_call(record, status='unknown')
    reopened = RuntimeStore(runtime.store)
    assert reopened.script_execution_environment(task, record) == evidence
    assert reopened.script_execution_environment(task, old_call) is None


def test_script_environment_persistence_failure_rolls_back_dispatch_and_budget(script_task):
    import sqlite3
    runtime, task, session, _, _, _ = script_task
    before_calls = runtime.tool_calls(task)
    before_budget = runtime.task(task)['tool_calls']
    with runtime.store.session() as db:
        db.execute("""CREATE TRIGGER fail_environment BEFORE INSERT ON runtime_script_environments
            BEGIN SELECT RAISE(ABORT, 'environment persistence failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match='environment persistence failed'):
        runtime.record_tool_call(task, session, ToolCall('failed-environment', 'bash', {}),
                                 status='dispatched', script_environment={'digest': 'fixture'})
    assert runtime.tool_calls(task) == before_calls
    assert runtime.task(task)['tool_calls'] == before_budget


def test_workspace_snapshot_preserves_empty_directories_and_intermediate_files(tmp_path):
    (tmp_path / 'deliverables/empty').mkdir(parents=True)
    (tmp_path / 'cache').mkdir()
    (tmp_path / 'cache/data.bin').write_bytes(b'\xff\0')
    raw, manifest, failure = script_outputs.capture_script_outputs(tmp_path, include_directories=True)
    assert failure is None
    assert {item['path'] for item in manifest} == {'deliverables/', 'deliverables/empty/', 'cache/', 'cache/data.bin'}
    with ZipFile(BytesIO(raw)) as archive:
        assert archive.getinfo('deliverables/empty/').is_dir()
        assert archive.read('cache/data.bin') == b'\xff\0'


@pytest.mark.parametrize('failed', [False, True])
def test_script_initial_workspace_is_frozen_before_dispatch_not_reconstructed(script_task, failed):
    runtime, task, session, _, old_call, delivery = script_task
    if failed:
        (delivery / 'external').symlink_to(delivery.parent / 'state.sqlite3')
    snapshot = script_outputs.capture_script_outputs(delivery, include_directories=True)
    call = runtime.record_tool_call(task, session, ToolCall('workspace-before-script', 'bash', {}),
                                   status='dispatched', script_workspace=snapshot)
    saved = runtime.script_initial_workspace(task, call)
    assert saved['failure'] == ('script_output_not_regular' if failed else None)
    (delivery / 'report.html').write_bytes(b'changed after dispatch')
    runtime.finish_tool_call(call, status='unknown')
    assert RuntimeStore(runtime.store).script_initial_workspace(task, call) == saved
    assert runtime.script_initial_workspace(task, old_call) is None
    assert runtime.script_initial_workspace(task + 1, call) is None
    if failed:
        assert saved['content'] is None and saved['manifest'] == []
    else:
        assert sha256(saved['content']).hexdigest() == saved['sha256']
        with ZipFile(BytesIO(saved['content'])) as archive:
            assert archive.read('report.html') == b'<html>original\r\n</html>'


def test_workspace_snapshot_failure_to_persist_rolls_back_environment_and_call(script_task):
    import sqlite3
    runtime, task, session, _, _, delivery = script_task
    calls = runtime.tool_calls(task)
    budget = runtime.task(task)['tool_calls']
    with runtime.store.session() as db:
        db.execute("""CREATE TRIGGER fail_workspace BEFORE INSERT ON runtime_script_workspaces
            BEGIN SELECT RAISE(ABORT, 'workspace persistence failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match='workspace persistence failed'):
        runtime.record_tool_call(task, session, ToolCall('workspace-failure', 'bash', {}),
            status='dispatched', script_environment={'digest': 'fixture'},
            script_workspace=script_outputs.capture_script_outputs(delivery, include_directories=True))
    assert runtime.tool_calls(task) == calls
    assert runtime.task(task)['tool_calls'] == budget
    with runtime.store.session() as db:
        assert db.execute('SELECT count(*) FROM runtime_script_environments').fetchone()[0] == 0
