from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import subprocess

import pytest

from personal_ai.artifacts.file_evidence import capture_verified_file, FILE_EVIDENCE_LIMIT
from personal_ai.capabilities.registry import ToolRegistry
from personal_ai.domain.calls import ToolCall
from personal_ai.persistence.database import Store
from personal_ai.persistence.repositories.runtime import RuntimeStore
from personal_ai.policy import PermissionBroker, PolicyReview


@pytest.mark.parametrize('raw,expected', [
    (b'\xef\xbb\xbfA\r\nB\r\n', b'\xef\xbb\xbfA\r\nC\r\n'),
    (b'A\r\nB\n', b'A\r\nC\r\n'),
    (b'A\nB\r\n', b'A\nC\n'),
    (b'A\rB\r', b'A\nC\n'),
    (b'A\nB', b'A\nC'),
])
def test_edit_expected_hash_matches_locked_pi_bytes(tmp_path, raw, expected):
    target = tmp_path / 'report.md'
    target.write_bytes(raw)
    decision = PolicyReview(writable_roots=(tmp_path,)).review(
        ToolCall('edit-1', 'edit', {'path': str(target), 'old_text': 'B', 'new_text': 'C'}),
        ToolRegistry().get('edit'))
    assert decision.allowed
    assert decision.edit_preview['after_sha256'] == sha256(expected).hexdigest()
    script = """import { createEditTool } from './node_modules/@earendil-works/pi-coding-agent/dist/core/tools/edit.js';
await createEditTool(process.cwd()).execute('test', {path: process.argv[1], edits: [{oldText:'B', newText:'C'}]});"""
    subprocess.run([str(Path('node_modules/.bin/node').resolve()), '--input-type=module', '-e', script, str(target)],
                   check=True, capture_output=True, timeout=20)
    assert target.read_bytes() == expected
    assert capture_verified_file(decision.edit_preview) == (expected, None)


def test_edit_rejects_final_bytes_exceeding_limit(tmp_path):
    target = tmp_path / 'report.md'
    target.write_text('A' * (FILE_EVIDENCE_LIMIT - 1) + 'B')
    decision = PolicyReview(writable_roots=(tmp_path,)).review(
        ToolCall('edit-1', 'edit', {'path': str(target), 'old_text': 'B', 'new_text': 'CC'}),
        ToolRegistry().get('edit'))
    assert not decision.allowed and decision.reason == 'edit_preview_limit'


@pytest.mark.parametrize('scenario,reason', [
    ('changed', 'file_evidence_hash_mismatch'), ('large', 'file_evidence_limit'),
    ('invalid_utf8', 'file_evidence_not_text'), ('nul', 'file_evidence_not_text'),
    ('symlink', 'file_evidence_unreadable'), ('parent_symlink', 'file_evidence_unreadable'),
    ('directory', 'file_evidence_not_regular'), ('missing', 'file_evidence_unreadable'),
])
def test_file_capture_rejects_unverified_data(tmp_path, scenario, reason):
    folder = tmp_path / 'outputs'
    folder.mkdir()
    target = folder / 'report.md'
    raw = b'expected output'
    if scenario == 'large':
        raw = b'a' * (FILE_EVIDENCE_LIMIT + 1)
    elif scenario == 'invalid_utf8':
        raw = b'\xff'
    elif scenario == 'nul':
        raw = b'a\x00b'
    target.write_bytes(raw)
    preview = {'path': str(target), 'after_sha256': sha256(raw).hexdigest()}
    if scenario == 'changed':
        target.write_bytes(b'private unrelated content')
    elif scenario == 'symlink':
        target.unlink()
        target.symlink_to(tmp_path / 'private')
        (tmp_path / 'private').write_bytes(raw)
    elif scenario == 'parent_symlink':
        folder.rename(tmp_path / 'elsewhere')
        folder.symlink_to(tmp_path / 'elsewhere', target_is_directory=True)
    elif scenario == 'directory':
        target.unlink()
        target.mkdir()
    elif scenario == 'missing':
        target.unlink()
    assert capture_verified_file(preview) == (None, reason)


@pytest.fixture
def writing_task(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('生成文件', skill_version='version-1')
    session = runtime.create_session(task)
    permission = PermissionBroker()
    permission.authorize({'artifact.write', 'artifact.edit'}, expires_at=datetime.max.replace(tzinfo=timezone.utc),
                         write_roots=[str(tmp_path)])
    runtime.set_permission(task, permission)
    target = tmp_path / 'report.md'
    decision = PolicyReview(writable_roots=(tmp_path,)).review(
        ToolCall('write-1', 'write', {'path': str(target), 'content': '# 原始文件\r\n'}),
        ToolRegistry().get('write'))
    record = runtime.record_tool_call(task, session, ToolCall('write-1', 'write'), status='dispatched',
                                     side_effect='filesystem', edit_preview=decision.edit_preview)
    return runtime, task, session, permission, target, record


def test_successful_write_is_frozen_once_and_read_after_reopen(writing_task):
    runtime, task, session, _, target, record = writing_task
    raw = '# 原始文件\r\n'.encode()
    target.write_bytes(raw)
    runtime.finish_tool_call(record, status='ok', side_effect='filesystem')
    artifact, = runtime.artifacts(task)
    assert artifact['kind'] == 'runtime_file' and artifact['skill_version'] == 'version-1'
    assert 'content' not in artifact
    original = runtime.read_artifact(task, artifact['id'])
    assert original['content'].encode() == raw and original['sha256'] == sha256(raw).hexdigest()
    target.write_text('后续文件版本')
    runtime.finish_tool_call(record, status='ok', side_effect='filesystem')
    assert len(runtime.artifacts(task)) == 1
    assert RuntimeStore(runtime.store).read_artifact(task, artifact['id']) == original
    event, = [item for item in runtime.events(task) if item['type'] == 'artifact_written']
    assert '原始文件' not in json.dumps(event, ensure_ascii=False)


@pytest.mark.parametrize('state', ['revoked', 'expired', 'changed', 'missing', 'failed', 'cancelled', 'unknown'])
def test_unverified_write_keeps_tool_result_but_never_claims_file(writing_task, state):
    runtime, task, session, permission, target, record = writing_task
    target.write_bytes('# 原始文件\r\n'.encode())
    if state == 'revoked':
        permission.revoke()
        runtime.set_permission(task, permission)
    elif state == 'expired':
        permission.expires_at = datetime(2000, 1, 1, tzinfo=timezone.utc)
        runtime.set_permission(task, permission)
    elif state == 'changed':
        target.write_text('未授权替换的秘密内容')
    elif state == 'missing':
        target.unlink()
    status = state if state in ('failed', 'cancelled', 'unknown') else 'ok'
    runtime.finish_tool_call(record, status=status, side_effect='filesystem')
    assert runtime.artifacts(task) == []
    assert runtime.tool_calls(task)[0]['status'] == status
    assert '秘密内容' not in json.dumps(runtime.events(task), ensure_ascii=False)


def test_duplicate_file_result_does_not_duplicate_messages_or_events(writing_task):
    runtime, task, session, _, target, record = writing_task
    target.write_bytes('# 原始文件\r\n'.encode())
    result = dict(status='ok', side_effect='filesystem', content='写入成功')
    runtime.finish_tool_call(record, **result)
    messages = runtime.messages(session)
    events = runtime.events(task)
    calls = runtime.tool_calls(task)
    runtime.finish_tool_call(record, **result)
    assert runtime.messages(session) == messages
    assert runtime.events(task) == events
    assert runtime.tool_calls(task) == calls
    assert len(runtime.artifacts(task)) == 1


@pytest.mark.parametrize('first,later', [
    ('ok', 'failed'), ('failed', 'ok'), ('cancelled', 'ok'), ('denied', 'ok'),
])
def test_conflicting_file_result_preserves_first_result(writing_task, first, later):
    runtime, task, session, _, target, record = writing_task
    target.write_bytes('# 原始文件\r\n'.encode())
    runtime.finish_tool_call(record, status=first, content='首次结果')
    calls = runtime.tool_calls(task)
    artifacts = runtime.artifacts(task)
    messages = runtime.messages(session)
    events = runtime.events(task)
    with pytest.raises(ValueError, match='tool_result_conflict'):
        runtime.finish_tool_call(record, status=later, content='冲突结果')
    assert runtime.tool_calls(task) == calls
    assert runtime.artifacts(task) == artifacts
    assert runtime.messages(session) == messages
    assert runtime.events(task) == events


@pytest.mark.parametrize('scenario', ['match', 'empty', 'mismatch', 'revoked', 'failed', 'undispatched'])
def test_frozen_read_evidence_matches_authorized_bytes_at_completion(tmp_path, scenario):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('读取源材料')
    session = runtime.create_session(task)
    path = tmp_path / 'source.md'
    text = '' if scenario == 'empty' else '源材料\r\n'
    path.write_bytes(text.encode())
    permission = PermissionBroker()
    permission.authorize({'document.read'}, expires_at=datetime.max.replace(tzinfo=timezone.utc),
                         read_files=[str(path)])
    runtime.set_permission(task, permission)
    call = ToolCall('read-1', 'read', {'path': str(path)})
    dispatch = 'proposed' if scenario == 'undispatched' else 'dispatched'
    record = runtime.record_tool_call(task, session, call, status=dispatch, side_effect='none')
    if scenario == 'revoked':
        permission.revoke()
        runtime.set_permission(task, permission)
    if scenario == 'mismatch':
        path.write_text('不同于读取结果的正文')
    status = 'failed' if scenario == 'failed' else 'ok'
    result = json.dumps({'status': status, 'summary': text}, ensure_ascii=False)
    runtime.finish_tool_call(record, status=status, side_effect='none', content=result, native_read_path=str(path))
    path.write_text('文件后续版本')
    runtime.finish_tool_call(record, status=status, side_effect='none', content=result, native_read_path=str(path))
    trace, = RuntimeStore(runtime.store).call_trace(task)['tool_calls']
    assert trace['status'] == status
    assert str(path) not in json.dumps(trace)
    if scenario in {'match', 'empty'}:
        assert trace['read_evidence_sha256'] == sha256(text.encode()).hexdigest()
    else:
        assert 'read_evidence_sha256' not in trace


def test_same_turn_replay_write_read_requires_verified_output_even_if_host_file_matches(tmp_path):
    target = tmp_path / 'report.md'
    expected = b'isolated output'
    digest = sha256(expected).hexdigest()
    target.write_bytes(expected)
    policy = PolicyReview(allowed_roots=(tmp_path,), writable_roots=(tmp_path,),
                          replay_read_digests={target: {digest}}, replay_write_digests={target: digest})
    read = ToolCall('read', 'read', {'path': str(target)})
    binding = ToolRegistry().get('read')
    assert policy.review(read, binding).reason == 'replay_write_output_unavailable'
    policy.replay_write_results[target] = None
    assert policy.review(read, binding).reason == 'replay_write_output_unavailable'
    policy.replay_write_results[target] = b'wrong output'
    assert policy.review(read, binding).reason == 'replay_read_evidence_changed'
    policy.replay_write_results[target] = expected
    target.unlink()
    assert policy.review(read, binding, require_existing_read=True).read_snapshot == expected
