from hashlib import sha256
from io import BytesIO
import os
from zipfile import ZipFile

import pytest

from personal_ai.artifacts import script_inputs
from personal_ai.domain.calls import ToolCall
from personal_ai.persistence.database import Store
from personal_ai.persistence.repositories.runtime import RuntimeStore


def test_exact_input_files_preserve_binary_and_ignore_siblings(tmp_path):
    first = tmp_path / 'input.bin'
    second = tmp_path / 'text.md'
    first.write_bytes(b'\0\xff')
    second.write_bytes('中文\r\n'.encode())
    (tmp_path / 'private').write_bytes(b'not approved')
    raw, manifest, failure = script_inputs.capture_script_inputs([second, first])
    assert failure is None
    assert {item['path'] for item in manifest} == {str(first), str(second)}
    with ZipFile(BytesIO(raw)) as archive:
        assert len(archive.namelist()) == 2
        for item in manifest:
            content = archive.read(item['entry'])
            assert content == (first if item['path'] == str(first) else second).read_bytes()
            assert sha256(content).hexdigest() == item['sha256']


@pytest.mark.parametrize('case', ['link', 'parent_link', 'missing', 'directory', 'fifo', 'large', 'count'])
def test_unfreezable_inputs_never_return_partial_content(tmp_path, monkeypatch, case):
    allowed = tmp_path / 'a'
    allowed.write_bytes(b'valid')
    target = tmp_path / 'z'
    target.write_bytes(b'content')
    if case == 'link':
        target.unlink(); target.symlink_to(allowed)
    elif case == 'parent_link':
        alias = tmp_path / 'alias'
        alias.symlink_to(tmp_path, target_is_directory=True)
        target = alias / 'z'
    elif case == 'missing':
        target.unlink()
    elif case == 'directory':
        target.unlink(); target.mkdir()
    elif case == 'fifo':
        target.unlink(); os.mkfifo(target)
    elif case == 'large':
        monkeypatch.setattr(script_inputs, 'SCRIPT_OUTPUT_BYTES', 6)
    elif case == 'count':
        monkeypatch.setattr(script_inputs, 'SCRIPT_OUTPUT_FILES', 1)
    raw, manifest, failure = script_inputs.capture_script_inputs([allowed, target])
    assert raw is None and manifest == [] and failure.startswith('script_input_')


def test_input_snapshot_survives_original_deletion_and_runtime_restart(tmp_path):
    material = tmp_path / 'approved.bin'
    material.write_bytes(b'\0\xffinput')
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('script task')
    session = runtime.create_session(task)
    record = runtime.record_tool_call(task, session, ToolCall('script', 'bash', {}), status='dispatched',
        script_inputs=script_inputs.capture_script_inputs([material]))
    saved = runtime.script_input_snapshot(task, record)
    material.unlink()
    runtime.finish_tool_call(record, status='unknown')
    assert RuntimeStore(runtime.store).script_input_snapshot(task, record) == saved
    assert runtime.script_input_snapshot(task + 1, record) is None
    with ZipFile(BytesIO(saved['content'])) as archive:
        assert archive.read(saved['manifest'][0]['entry']) == b'\0\xffinput'


def test_empty_input_set_differs_from_missing_evidence():
    raw, manifest, failure = script_inputs.capture_script_inputs([])
    assert raw is not None and manifest == [] and failure is None
    with ZipFile(BytesIO(raw)) as archive:
        assert archive.namelist() == []


def test_input_persistence_failure_rolls_back_call_budget_and_other_evidence(tmp_path):
    import sqlite3

    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('script task')
    session = runtime.create_session(task)
    with runtime.store.session() as db:
        db.execute("""CREATE TRIGGER reject_input_snapshot BEFORE INSERT ON runtime_script_inputs
                      BEGIN SELECT RAISE(ABORT, 'input storage failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match='input storage failed'):
        runtime.record_tool_call(task, session, ToolCall('script', 'bash', {}), status='dispatched',
            script_environment={'digest': 'original'}, script_workspace=(None, [], None),
            script_inputs=script_inputs.capture_script_inputs([]))
    with runtime.store.session() as db:
        assert db.execute('SELECT tool_calls FROM runtime_tasks WHERE id=?', (task,)).fetchone()[0] == 0
        for table in ('runtime_tool_calls', 'runtime_script_environments',
                      'runtime_script_workspaces', 'runtime_script_inputs'):
            assert db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 0
