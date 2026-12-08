"""原任务证据选择：不读当前路径，不补造缺失的历史状态。"""
from copy import deepcopy
from hashlib import sha256

import pytest

from personal_ai.artifacts.script_inputs import capture_script_inputs
from personal_ai.artifacts.script_outputs import capture_script_outputs
from personal_ai.evaluation.script_inputs import frozen_script_inputs
from personal_ai.persistence.database import StateConflict
from personal_ai.skills.script_evidence import script_replay_options


@pytest.fixture
def evidence(tmp_path):
    source = tmp_path / '原材料.csv'
    source.write_bytes(b'original\r\n')
    raw, manifest, failure = capture_script_inputs([source])
    inputs = {'content': raw, 'sha256': sha256(raw).hexdigest(), 'failure': failure,
              'manifest': [item | {'mount_source': 'snapshot'} for item in manifest]}
    source.unlink()
    workspace = tmp_path / 'work'
    workspace.mkdir()
    (workspace / 'seed.bin').write_bytes(b'\0\xff')
    raw, manifest, failure = capture_script_outputs(workspace, include_directories=True)
    initial = {'content': raw, 'manifest': manifest, 'sha256': sha256(raw).hexdigest(), 'failure': failure}
    environment = {'script_runtime': {'digest': 'fixture-only'}, 'digest': 'fixture'}
    first = {'tool_record_id': 2, 'status': 'ok', 'is_replay_start': True,
             'environment': environment, 'inputs': inputs, 'initial_workspace': initial}
    last = deepcopy(first) | {'tool_record_id': 4, 'is_replay_start': False, 'initial_workspace': None}
    return [{'tool_record_id': 1, 'status': 'unknown', 'is_replay_start': False}, first,
            {'tool_record_id': 3, 'status': 'denied', 'is_replay_start': False}, last]


def test_uses_first_call_after_boundary_and_ignores_prior_history_and_denials(evidence):
    options = script_replay_options(evidence)
    assert options['initial_workspace'] == evidence[1]['initial_workspace']
    assert list(options['input_paths'].values()) == ['inputs/0001/原材料.csv']
    assert frozen_script_inputs(options['input_snapshot'], options['input_paths']) == {
        'inputs/0001/原材料.csv': b'original\r\n'}


@pytest.mark.parametrize('change', ['legacy', 'duplicate', 'unknown', 'timeout', 'cancelled', 'dispatched',
                                   'missing_environment', 'missing_inputs', 'environment_changed', 'input_changed',
                                   'workspace_corrupt', 'input_corrupt', 'denied_start'])
def test_incomplete_or_changed_history_is_not_repaired_from_current_files(evidence, change):
    if change == 'legacy':
        for item in evidence:
            item.pop('is_replay_start')
    elif change == 'duplicate':
        evidence[-1]['is_replay_start'] = True
    elif change in {'unknown', 'timeout', 'cancelled', 'dispatched'}:
        evidence[-1]['status'] = change
    elif change == 'denied_start':
        evidence[1]['status'] = 'denied'
    elif change == 'missing_environment':
        evidence[1]['environment'] = None
    elif change == 'missing_inputs':
        evidence[1]['inputs'] = None
    elif change == 'environment_changed':
        evidence[-1]['environment']['digest'] = 'changed'
    elif change == 'input_changed':
        evidence[-1]['inputs']['sha256'] = 'changed'
    elif change == 'workspace_corrupt':
        evidence[1]['initial_workspace']['sha256'] = 'changed'
    elif change == 'input_corrupt':
        for item in (evidence[1], evidence[-1]):
            item['inputs']['sha256'] = 'changed'
    with pytest.raises(StateConflict):
        script_replay_options(evidence)


def test_replay_ignores_only_proven_undispatched_cancellation_after_start(evidence):
    evidence[-1].update(status='cancelled', reason='tool_dispatch_interrupted')
    assert script_replay_options(evidence)['initial_workspace'] == evidence[1]['initial_workspace']
    evidence[-1]['reason'] = 'tool_result_missing'
    with pytest.raises(StateConflict, match='未确认结果'):
        script_replay_options(evidence)


def test_known_failed_execution_retains_original_start(evidence):
    evidence[1]['status'] = 'failed'
    assert script_replay_options(evidence)['initial_workspace'] == evidence[1]['initial_workspace']
