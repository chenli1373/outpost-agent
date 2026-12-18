import asyncio
import json
from pathlib import Path

import pytest

from personal_ai.application.harness_repair import (
    propose_runtime_harness_repair, review_contract, run_isolated_runtime_replay, run_queued_review_repair,
    verify_runtime_harness_proposal,
)
from personal_ai.persistence.database import Store
from personal_ai.workflows import Workflow
from personal_ai.workflows.research import SPEC


@pytest.fixture
def queued_repair(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'state.sqlite3')
    store.set_auto(inbox, True, daily_limit=4)
    ticket_id = store.ingest(str(inbox / 'packet.md'), 'digest', '私有工单材料', SPEC.skill_baseline,
                             auto_model='test')
    ticket = store.claim(inbox)
    trigger = {
        'ticket_id': ticket_id, 'attempt': ticket['attempts'], 'stage': 'Review',
        'diagnosis': 'json_invalid', 'epoch': store.authorization_epoch(inbox, 'test'),
        'model': 'test', 'contract': review_contract(SPEC.checks), 'baseline_repair_id': None,
    }
    store.change(ticket_id, 'running', 'failed', draft='保留的原稿', review_repair=(inbox, trigger, 3))
    queued = store.claim_review_format_repair()
    options = {'model': 'test', 'workflows': {inbox: Workflow(SPEC, None)},
               'intake_pause_generation': {inbox: 0}, 'pause_generation': 0}
    return store, inbox, queued, options


@pytest.mark.parametrize(('budget', 'status', 'calls'), [(1, 'failed', 1), (2, 'needs_review', 2),
                                                       (4, 'needs_review', 4)])
def test_repair_service_observes_budget_and_keeps_independent_tie_unpublished(queued_repair, budget, status, calls):
    store, inbox, queued, options = queued_repair
    store.set_auto(inbox, True, daily_limit=budget)
    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        return ('{"hint":"只返回 JSON 对象。"}' if len(prompts) == 1
                else '{"verdict":"revise","findings":["记录与结论不一致"]}')

    asyncio.run(run_queued_review_repair(store, runner, queued, **options))
    repair = store.get_repair(queued['id'])
    assert repair['status'] == status
    assert len(prompts) == store.automatic_usage()['used'] == calls
    assert all('私有工单材料' not in prompt and '保留的原稿' not in prompt for prompt in prompts)
    assert store.get(queued['trigger']['ticket_id'])['draft'] == '保留的原稿'
    assert store.review_format_release(inbox, 'test') is None
    if budget == 1:
        assert repair['error'] == 'automatic_call_limit'
    elif budget == 4:
        verification = store.get_repair(queued['id'] + 1)
        assert verification['status'] == 'completed'
        assert verification['history'][0]['comparison'] == 'tie'
        assert repair['usage']['attempted_dispatches'] == 2
        assert verification['usage']['attempted_dispatches'] == 2
    with store.session() as db:
        assert db.execute('SELECT COUNT(*) FROM repair_runs').fetchone()[0] == (2 if budget == 4 else 1)


@pytest.mark.parametrize('change', ['revoke', 'pause_and_resume'])
def test_repair_service_rechecks_authorization_before_next_dispatch(queued_repair, change):
    store, inbox, queued, options = queued_repair
    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        if change == 'revoke':
            store.set_auto(inbox, False)
        else:
            options['intake_pause_generation'][inbox] += 1
            store.pause(inbox)
            store.set_auto(inbox, True)
        return '{"hint":"只返回 JSON 对象。"}'

    asyncio.run(run_queued_review_repair(store, runner, queued, **options))
    repair = store.get_repair(queued['id'])
    assert repair['status'] == 'failed'
    assert repair['error'] == ('review_format_authorization_changed' if change == 'revoke'
                               else 'review_format_intake_paused')
    assert len(prompts) == store.automatic_usage()['used'] == 1
    assert repair['usage']['attempted_dispatches'] == 1
    assert 'candidate' not in repair['history'][0]
    assert store.review_format_release(inbox, 'test') is None


def _runtime_handoff(tmp_path, reason='RuntimeError'):
    from personal_ai.persistence.repositories.runtime import RuntimeStore

    store = Store(tmp_path / 'tickets.sqlite3')
    runtime = RuntimeStore(store)
    task_id = runtime.create_task('受控 Harness 修复')
    session_id = runtime.create_session(task_id)
    runtime.finish(task_id, session_id, 'failed', reason=reason)
    diagnosis = {
        'task_id': task_id, 'status': 'failed', 'category': 'runtime_failure', 'reason': reason,
        'repair_layer': 'harness', 'next_action': '进入受控入口', 'rsi_ready': False,
        'evidence': {'attempt_ids': [runtime.session(session_id)['attempt_id']], 'model_call_ids': [],
                     'tool_call_ids': [], 'event_ids': []},
    }
    return store, store.handoff_runtime_repair(task_id, diagnosis)


def test_runtime_harness_prompt_shares_evidence_ids_and_keeps_diagnostics_local(tmp_path):
    from personal_ai.persistence.repositories.runtime import RuntimeStore
    from personal_ai.runtime import RuntimeService

    store = Store(tmp_path / 'state.sqlite3')
    runtime = RuntimeStore(store)
    task_id = runtime.create_task('受控 Harness 修复')
    session_id = runtime.create_session(task_id)
    runtime.event(task_id, session_id, 'manual_context_compaction_failed', {
        'summary_status': 'failed', 'summary_reason': 'summary_byte_limit',
    })
    runtime.finish(task_id, session_id, 'failed', reason='RuntimeError')
    handoff = RuntimeService(runtime, None).handoff_repair(task_id)
    evidence = handoff['diagnosis']['evidence']
    assert evidence['manual_compaction_failures'][0]['summary_reason'] == 'summary_byte_limit'

    async def run(attempt, prompt):
        sent = json.loads(prompt.split('失败元数据：', 1)[1].splitlines()[0])
        assert sent['reason'] == 'RuntimeError'
        assert sent['evidence'] == {key: evidence[key] for key in (
            'attempt_ids', 'model_call_ids', 'tool_call_ids', 'event_ids',
        )}
        return '{"change_kind":"flow","summary":"故障定位","verification":["固定测试"],"risk":"受控"}'

    repair = asyncio.run(propose_runtime_harness_repair(store, handoff['repair_id'], run, lambda: None))
    assert repair['history'][0]['diagnosis']['evidence'] == evidence


def test_runtime_harness_proposal_is_structured_and_unpublished(tmp_path):
    store, repair_id = _runtime_handoff(tmp_path)
    prompts = []

    async def run(attempt, prompt):
        prompts.append((attempt, prompt))
        return '{"change_kind":"flow","summary":"修复状态转换","verification":["运行 Runtime 回归"],"risk":"不修改授权边界"}'

    result = asyncio.run(propose_runtime_harness_repair(store, repair_id, run, lambda: None))
    assert result['status'] == 'needs_review'
    assert result['error'] is None
    assert len(prompts) == 1
    assert result['history'][-1]['stage'] == 'proposal'
    assert result['history'][-1]['history'][0]['candidate']['change_kind'] == 'flow'
    assert '原始失败材料' not in prompts[0][1]
    assert 'src/personal_ai/application' in prompts[0][1]
    assert 'src/personal_ai/persistence/repositories' in prompts[0][1]
    assert '接口层' in prompts[0][1]
    assert '不要执行代码或修改文件' in prompts[0][1]
    assert '补丁字段中可以包含代码' in prompts[0][1]
    assert '清单为空时给出修复计划' in prompts[0][1]
    assert 'summary 只陈述诊断结论及实际建议' in prompts[0][1]
    assert '对受保护边界的承诺和证据不足的限制写在 risk' in prompts[0][1]
    assert '可补丁目标：[]' in prompts[0][1]
    assert '不要输出代码' not in prompts[0][1]


def test_runtime_harness_proposal_stops_duplicate_schema_failures_for_review(tmp_path):
    store, repair_id = _runtime_handoff(tmp_path)
    calls = []

    async def run(attempt, prompt):
        calls.append(attempt)
        if attempt > 1:
            prior = json.loads(prompt.split('前轮结构化错误：', 1)[1])
            assert len(prior) == attempt - 1
            assert all(item['diagnosis'] == 'summary:missing,verification:missing,risk:missing,extra_forbidden'
                       for item in prior)
            assert 'private_extra' not in prompt and 'private_value' not in prompt
        return '{"change_kind":"flow","private_extra":"private_value"}'

    result = asyncio.run(propose_runtime_harness_repair(store, repair_id, run, lambda: None))
    assert calls == [1, 2]
    assert result['status'] == 'needs_review'
    assert result['error'] == 'repeated_invalid_proposal'
    assert result['history'][-1]['history'][-1]['error'] == 'proposal_schema_invalid'


def test_runtime_harness_retries_with_specific_patch_field_diagnostics(tmp_path):
    store, repair_id = _runtime_handoff(tmp_path)
    plan = {'change_kind': 'flow', 'summary': '修复状态转换', 'verification': ['回归'], 'risk': '低'}
    target = 'src/personal_ai/runtime/engine.py'
    seen = []

    async def run(attempt, prompt):
        prior = json.loads(prompt.split('前轮结构化错误：', 1)[1])
        seen.append([item['diagnosis'] for item in prior])
        assert 'private_patch_text' not in prompt
        if attempt == 1:
            return json.dumps(plan | {'target': target})
        if attempt == 2:
            return json.dumps(plan | {'target': target, 'old_text': 'private_patch_text',
                                      'new_text': 'private_patch_text'})
        return json.dumps(plan)

    result = asyncio.run(propose_runtime_harness_repair(store, repair_id, run, lambda: None))
    assert seen == [[], ['patch_fields_incomplete'], ['patch_fields_incomplete', 'patch_unchanged']]
    assert (result['status'], result['attempts'], result['error']) == ('needs_review', 3, None)
    rounds = result['history'][-1]['history']
    assert [item['status'] for item in rounds] == ['invalid', 'invalid', 'proposed']
    assert rounds[-1]['candidate']['target'] is None


def test_runtime_harness_candidate_commit_rechecks_origin(tmp_path, monkeypatch):
    from personal_ai.persistence.database import StateConflict
    from personal_ai.persistence.repositories.runtime import RuntimeStore

    store, repair_id = _runtime_handoff(tmp_path)
    task_id = store.get_repair(repair_id)['trigger']['task_id']
    finish_round = store.finish_runtime_repair_round

    def finish(number, attempt, record):
        if record['status'] == 'proposed':
            RuntimeStore(store).create_attempt(task_id, reason='manual_retry')
        return finish_round(number, attempt, record)

    async def run(attempt, prompt):
        return '{"change_kind":"flow","summary":"故障定位","verification":["固定测试"],"risk":"受控"}'

    monkeypatch.setattr(store, 'finish_runtime_repair_round', finish)
    with pytest.raises(StateConflict, match='原始失败轮次已变化'):
        asyncio.run(propose_runtime_harness_repair(store, repair_id, run, lambda: None))

    repair = store.get_repair(repair_id)
    assert (repair['status'], repair['attempts'], repair['error']) == ('failed', 1, 'StateConflict')
    round_record, = repair['history'][-1]['history']
    assert round_record == {'attempt': 1, 'status': 'failed', 'error': 'StateConflict'}


def test_runtime_harness_completed_round_survives_restart(tmp_path):
    store, repair_id = _runtime_handoff(tmp_path)
    store.claim_runtime_repair(repair_id)
    attempt = store.reserve_runtime_repair_round(repair_id)
    candidate = {'change_kind': 'flow', 'summary': '修复状态转换', 'verification': ['回归'], 'risk': '低'}

    store.finish_runtime_repair_round(repair_id, attempt, {
        'status': 'proposed', 'candidate': candidate, 'artifact_kind': 'repair_plan',
    })
    Store(store.path).recover()

    repair = store.get_repair(repair_id)
    assert repair['status'] == 'needs_review'
    assert repair['error'] is None and repair['attempts'] == 1
    assert repair['history'][-1]['history'][-1]['candidate'] == candidate


def test_runtime_harness_proposal_cannot_be_generated_twice_without_verification(tmp_path):
    store, repair_id = _runtime_handoff(tmp_path)

    async def run(attempt, prompt):
        return '{"change_kind":"flow","summary":"修复","verification":["回归"],"risk":"低"}'

    asyncio.run(propose_runtime_harness_repair(store, repair_id, run, lambda: None))
    with pytest.raises(Exception, match='已经生成候选'):
        asyncio.run(propose_runtime_harness_repair(store, repair_id, run, lambda: None))


def test_runtime_harness_structural_verification_is_explicitly_not_behavioral(tmp_path):
    from personal_ai.application.harness_repair import verify_runtime_harness_proposal

    store, repair_id = _runtime_handoff(tmp_path)

    async def run(attempt, prompt):
        return '{"change_kind":"flow","summary":"修复状态转换","verification":["运行 Runtime 回归"],"risk":"不修改授权边界"}'

    asyncio.run(propose_runtime_harness_repair(store, repair_id, run, lambda: None))
    result = verify_runtime_harness_proposal(store, repair_id)
    assert result['verdict'] == 'pass'
    assert result['verification_kind'] == 'structural_only'
    assert result['status'] == 'needs_review'
    assert store.get_repair(repair_id)['history'][-1]['stage'] == 'verification'


def test_runtime_harness_structural_verdict_commit_rechecks_origin(tmp_path, monkeypatch):
    from personal_ai.application import harness_repair
    from personal_ai.persistence.database import StateConflict
    from personal_ai.persistence.repositories.runtime import RuntimeStore

    store, repair_id = _runtime_handoff(tmp_path)

    async def run(attempt, prompt):
        return '{"change_kind":"flow","summary":"故障定位","verification":["固定测试"],"risk":"受控"}'

    original = asyncio.run(propose_runtime_harness_repair(store, repair_id, run, lambda: None))
    validate = harness_repair.validate_runtime_patch

    def validate_and_retry(candidate):
        verdict = validate(candidate)
        RuntimeStore(store).create_attempt(original['trigger']['task_id'], reason='manual_retry')
        return verdict

    monkeypatch.setattr(harness_repair, 'validate_runtime_patch', validate_and_retry)
    with pytest.raises(StateConflict, match='原始失败轮次已变化'):
        harness_repair.verify_runtime_harness_proposal(store, repair_id)

    assert store.get_repair(repair_id) == original


def test_runtime_harness_structural_verification_rejects_protected_boundary(tmp_path):
    from personal_ai.application.harness_repair import verify_runtime_harness_proposal

    store, repair_id = _runtime_handoff(tmp_path)

    async def run(attempt, prompt):
        return '{"change_kind":"flow","summary":"修改权限边界","verification":["检查"],"risk":"高"}'

    asyncio.run(propose_runtime_harness_repair(store, repair_id, run, lambda: None))
    result = verify_runtime_harness_proposal(store, repair_id)
    assert result['verdict'] == 'fail'
    assert '权限边界' in result['errors'][0]


@pytest.mark.parametrize('reason', ['provider_protocol', 'provider_http_503', 'provider_error', 'pi_settings', 'output_limit', 'max_turns'])
def test_runtime_harness_structural_verification_rejects_patch_for_non_patchable_reason(tmp_path, reason):
    store, repair_id = _runtime_handoff(tmp_path, reason=reason)

    async def run(attempt, prompt):
        return json.dumps({
            'change_kind': 'flow', 'summary': '修复协议流程',
            'verification': ['运行 Runtime 回归'], 'risk': '受控',
        }, ensure_ascii=False)

    asyncio.run(propose_runtime_harness_repair(store, repair_id, run, lambda: None))
    result = verify_runtime_harness_proposal(store, repair_id)
    assert result['verdict'] == 'fail'
    assert '不可修复' in result['errors'][0]
    assert result['status'] == 'needs_review'


def test_runtime_harness_isolated_patch_validation_never_writes_source(tmp_path):
    from personal_ai.application.harness_repair import verify_runtime_harness_proposal

    store, repair_id = _runtime_handoff(tmp_path)
    target = 'src/personal_ai/application/harness_repair.py'
    old = '"""A reviewable repair plan; it is never an applied code change."""'

    async def run(attempt, prompt):
        return json.dumps({
            'change_kind': 'flow', 'summary': '修复候选状态记录',
            'verification': ['运行 Harness 回归'], 'risk': '不修改权限边界',
            'target': target, 'old_text': old, 'new_text': '"""修复计划；仍不会直接应用。"""',
        }, ensure_ascii=False)

    source = (Path(__file__).resolve().parents[2] / target).read_text()
    asyncio.run(propose_runtime_harness_repair(store, repair_id, run, lambda: None, source_files=[target]))
    result = verify_runtime_harness_proposal(store, repair_id)
    assert result['verification_kind'] == 'isolated_patch'
    assert result['verdict'] == 'pass'
    assert result['patch']['target'] == target
    assert (Path(__file__).resolve().parents[2] / target).read_text() == source


@pytest.mark.parametrize('target', ['pyproject.toml', 'src/personal_ai/application/harness_repair.py'])
def test_runtime_harness_rejects_patch_without_explicit_source(tmp_path, target):
    from personal_ai.persistence.database import StateConflict

    store, repair_id = _runtime_handoff(tmp_path)

    async def run(attempt, prompt):
        return json.dumps({
            'change_kind': 'flow', 'summary': '修改配置', 'verification': ['检查'], 'risk': '高',
            'target': target, 'old_text': 'x', 'new_text': 'y',
        }, ensure_ascii=False)

    with pytest.raises(StateConflict, match='补丁目标未包含在本次显式提供的源码范围内'):
        asyncio.run(propose_runtime_harness_repair(store, repair_id, run, lambda: None))
    repair = store.get_repair(repair_id)
    assert repair['status'] == 'failed' and repair['attempts'] == 1
    assert not any('candidate' in item for entry in repair['history'] if entry.get('stage') == 'proposal'
                   for item in entry['history'])


def test_runtime_harness_replay_runs_fixed_tests_only_in_disposable_copy(tmp_path):
    from personal_ai.application.harness_repair import run_isolated_runtime_replay

    store, repair_id = _runtime_handoff(tmp_path)
    target = 'src/personal_ai/application/harness_repair.py'
    old = '"""A reviewable repair plan; it is never an applied code change."""'

    async def run(attempt, prompt):
        return json.dumps({
            'change_kind': 'flow', 'summary': '验证 Harness 候选',
            'verification': ['运行固定回归'], 'risk': '不修改生产文件',
            'target': target, 'old_text': old, 'new_text': '"""隔离回放候选。"""',
        }, ensure_ascii=False)

    source = (Path(__file__).resolve().parents[2] / target).read_text()
    asyncio.run(propose_runtime_harness_repair(store, repair_id, run, lambda: None, source_files=[target]))
    verify_runtime_harness_proposal(store, repair_id)
    result = run_isolated_runtime_replay(store, repair_id, timeout=60)
    assert result['verification_kind'] == 'isolated_test'
    assert result['production_applied'] is False
    assert result['isolation_mode'] in {'bubblewrap', 'process_environment'}
    assert result['tests'] == ['tests/workflows/test_harness_repair.py']
    assert (Path(__file__).resolve().parents[2] / target).read_text() == source



def test_runtime_harness_replay_does_not_inherit_host_credentials(tmp_path, monkeypatch):
    from personal_ai.application.harness_repair import run_isolated_runtime_replay

    store, repair_id = _runtime_handoff(tmp_path)
    target = 'src/personal_ai/application/harness_repair.py'
    old = '"""A reviewable repair plan; it is never an applied code change."""'

    async def run(attempt, prompt):
        return json.dumps({
            'change_kind': 'flow', 'summary': '验证回放环境',
            'verification': ['检查回放环境'], 'risk': '受控',
            'target': target, 'old_text': old, 'new_text': '"""隔离回放环境。"""',
        }, ensure_ascii=False)

    captured = {}

    def fake_run(command, *, cwd, env, **kwargs):
        captured.update({'command': command, 'cwd': cwd, 'env': env})
        return __import__('subprocess').CompletedProcess(command, 0, stdout='\npersonal-ai-fixed-tests=0:' + '0' * 64 + ':0:0:0\n', stderr='')

    monkeypatch.setenv('DEEPSEEK_API_KEY', 'should-not-leak')
    monkeypatch.setenv('OPENAI_API_KEY', 'should-not-leak')
    monkeypatch.setattr('personal_ai.application.harness_repair.subprocess.run', fake_run)

    asyncio.run(propose_runtime_harness_repair(store, repair_id, run, lambda: None, source_files=[target]))
    verify_runtime_harness_proposal(store, repair_id)
    result = run_isolated_runtime_replay(store, repair_id)

    expected_mode = 'bubblewrap' if Path('/usr/bin/bwrap').is_file() else 'unavailable'
    assert result['isolation_mode'] == expected_mode
    if expected_mode == 'bubblewrap':
        assert result['verdict'] == 'pass'
        assert captured['command'][0] == '/usr/bin/bwrap'
    else:
        assert result['verdict'] == 'unavailable'
        assert result['error'] == 'os_isolation_unavailable'
        assert captured == {}
    assert 'DEEPSEEK_API_KEY' not in captured['env']
    assert 'OPENAI_API_KEY' not in captured['env']
    assert captured['env']['PYTEST_DISABLE_PLUGIN_AUTOLOAD'] == '1'
    assert captured['env']['HOME'].startswith(str(captured['cwd']))
    assert captured['env']['TMPDIR'].startswith(str(captured['cwd']))



def test_runtime_harness_replay_records_startup_failure(tmp_path, monkeypatch):
    from personal_ai.application import harness_repair

    store, repair_id = _runtime_handoff(tmp_path)
    target = 'src/personal_ai/application/harness_repair.py'
    old = '"""A reviewable repair plan; it is never an applied code change."""'

    async def run(attempt, prompt):
        return json.dumps({
            'change_kind': 'flow', 'summary': '验证启动失败记录',
            'verification': ['检查结构化状态'], 'risk': '受控',
            'target': target, 'old_text': old, 'new_text': '"""启动失败记录。"""',
        }, ensure_ascii=False)

    def fail_to_start(*args, **kwargs):
        raise FileNotFoundError('宿主错误正文不应保存')

    monkeypatch.setattr(harness_repair.subprocess, 'run', fail_to_start)
    asyncio.run(propose_runtime_harness_repair(store, repair_id, run, lambda: None, source_files=[target]))
    verify_runtime_harness_proposal(store, repair_id)
    result = run_isolated_runtime_replay(store, repair_id)

    assert result['verdict'] == 'unavailable'
    assert result['error'] == 'replay_start_failed'
    assert result['isolation_mode'] == 'bubblewrap'
    assert '宿主错误正文' not in json.dumps(result, ensure_ascii=False)


def test_runtime_harness_apply_requires_replay_and_supports_rollback(tmp_path):
    from personal_ai.persistence.database import StateConflict
    from personal_ai.application.harness_repair import apply_runtime_repair, rollback_runtime_repair

    store, repair_id = _runtime_handoff(tmp_path)
    target = 'src/personal_ai/application/harness_repair.py'
    old = '"""A reviewable repair plan; it is never an applied code change."""'
    new = '"""应用前仍需审批。"""'

    async def run(attempt, prompt):
        return json.dumps({'change_kind': 'flow', 'summary': '隔离后应用候选',
                           'verification': ['固定回放'], 'risk': '受控',
                           'target': target, 'old_text': old, 'new_text': new}, ensure_ascii=False)

    asyncio.run(propose_runtime_harness_repair(store, repair_id, run, lambda: None, source_files=[target]))
    verify_runtime_harness_proposal(store, repair_id)
    # The source file is copied into a test root; production source remains untouched.
    source_root = Path(__file__).resolve().parents[2]
    replay = run_isolated_runtime_replay(store, repair_id, timeout=60)
    assert replay['verdict'] == 'pass'
    copy_root = tmp_path / 'copy'
    (copy_root / 'src/personal_ai/application').mkdir(parents=True)
    copy_path = copy_root / target
    copy_path.write_text((source_root / target).read_text())
    dependencies = ('tests/workflows/test_v1.py', 'tests/fixtures/skills/research.md',
                    'tests/fixtures/skills/weekly.md')
    assert {'tests/conftest.py', 'tests/workflows/conftest.py', *dependencies} <= replay['test_digests'].keys()
    for test in replay['test_digests']:
        copy_test = copy_root / test
        copy_test.parent.mkdir(parents=True, exist_ok=True)
        copy_test.write_bytes((source_root / test).read_bytes())
    before = copy_path.read_bytes(), store.get_repair(repair_id)
    for dependency in dependencies:
        fixture = copy_root / dependency
        original = fixture.read_bytes()
        fixture.write_bytes(original + b'\n# drift\n')
        with pytest.raises(StateConflict, match='固定测试清单或内容与回放记录不一致'):
            apply_runtime_repair(store, repair_id, approve=True, root=copy_root)
        assert (copy_path.read_bytes(), store.get_repair(repair_id)) == before
        fixture.write_bytes(original)
    applied = apply_runtime_repair(store, repair_id, approve=True, root=copy_root,
                                   service_process_id='applying-service')
    assert applied['status'] == 'applied'
    assert store.get_repair(repair_id)['history'][-1]['service_process_id'] == 'applying-service'
    assert new in copy_path.read_text()
    rolled = rollback_runtime_repair(store, repair_id, root=copy_root)
    assert rolled['status'] == 'rolled_back'
    assert old in copy_path.read_text()
    assert old in (source_root / target).read_text()


def test_runtime_harness_cli_replay_state_is_persisted_separately(tmp_path):
    store, repair_id = _runtime_handoff(tmp_path)
    store.transition_runtime_repair(repair_id, 'applied', {'stage': 'applied', 'production_applied': True})
    store.transition_runtime_repair(repair_id, 'cli_replay_running', {'stage': 'cli_replay_started', 'replay_task_id': 9})
    store.transition_runtime_repair(repair_id, 'cli_replay_failed', {
        'stage': 'cli_replay_finished', 'replay_task_id': 9,
        'task_status': 'failed', 'reason': 'model_timeout',
    })
    repair = store.get_repair(repair_id)
    assert repair['status'] == 'cli_replay_failed'
    assert [item['stage'] for item in repair['history']] == ['handoff', 'applied',
                                                               'cli_replay_started', 'cli_replay_finished']


def test_runtime_harness_can_rollback_after_cli_replay_failure(tmp_path):
    store, repair_id = _runtime_handoff(tmp_path)
    store.transition_runtime_repair(repair_id, 'applied', {'stage': 'applied', 'production_applied': True})
    store.transition_runtime_repair(repair_id, 'cli_replay_running', {'stage': 'cli_replay_started'})
    store.transition_runtime_repair(repair_id, 'cli_replay_failed', {'stage': 'cli_replay_finished', 'reason': 'failed'})
    store.transition_runtime_repair(repair_id, 'rolled_back', {'stage': 'rolled_back'})
    assert store.get_repair(repair_id)['status'] == 'rolled_back'


def test_runtime_harness_apply_requires_explicit_approval(tmp_path):
    from personal_ai.application.harness_repair import apply_runtime_repair
    from personal_ai.persistence.database import StateConflict

    store, repair_id = _runtime_handoff(tmp_path)
    with pytest.raises(StateConflict, match='明确批准'):
        apply_runtime_repair(store, repair_id)


def test_runtime_harness_state_transitions_are_one_way(tmp_path):
    from personal_ai.persistence.database import StateConflict

    store, repair_id = _runtime_handoff(tmp_path)
    store.transition_runtime_repair(repair_id, 'applied', {'stage': 'applied'})
    with pytest.raises(StateConflict, match='不能从 applied 变更为 applied'):
        store.transition_runtime_repair(repair_id, 'applied', {'stage': 'duplicate'})
    store.transition_runtime_repair(repair_id, 'cli_replay_running', {'stage': 'cli_replay_started'})
    with pytest.raises(StateConflict, match='不能从 cli_replay_running 变更为 rolled_back'):
        store.transition_runtime_repair(repair_id, 'rolled_back', {'stage': 'invalid'})


@pytest.fixture
def applied_root_repair(tmp_path, monkeypatch, request):
    """Use one source tree for proposal validation, application and rollback."""
    from hashlib import sha256
    from personal_ai.application import harness_repair

    root = tmp_path / 'source'
    target = 'src/personal_ai/application/example.py'
    path = root / target
    path.parent.mkdir(parents=True)
    source = '开始\n修复前\n结尾\n'
    path.write_text(source)
    monkeypatch.setattr(harness_repair, '__file__', str(root / 'src/personal_ai/application/harness_repair.py'))
    monkeypatch.setitem(harness_repair.ISOLATED_TESTS, target, ('tests/test_example.py',))
    fixed_test = root / 'tests/test_example.py'
    fixed_test.parent.mkdir()
    fixed_test.write_text('def test_example():\n    assert True\n')
    store, repair_id = _runtime_handoff(tmp_path)

    async def run(attempt, prompt):
        return json.dumps({
            'change_kind': 'flow', 'summary': '隔离源文件回归', 'verification': ['固定测试'], 'risk': '受控',
            'target': target, 'old_text': '修复前', 'new_text': getattr(request, 'param', '修复后'),
        }, ensure_ascii=False)

    asyncio.run(propose_runtime_harness_repair(store, repair_id, run, lambda: None, source_files=[target]))
    # Unit fixture only: does not establish real isolation or RSI acceptance.
    candidate = store.get_repair(repair_id)['history'][-1]['history'][-1]['candidate']
    store.record_repair_attempt(repair_id, {
        'stage': 'verification', 'verdict': 'pass',
        'candidate_digest': sha256(json.dumps(candidate, ensure_ascii=False, sort_keys=True).encode()).hexdigest(),
    })
    store.record_repair_attempt(repair_id, {
        'stage': 'isolated_replay', 'verdict': 'pass',
        'candidate_digest': sha256(json.dumps(candidate, ensure_ascii=False, sort_keys=True).encode()).hexdigest(),
        'patch': {'original_digest': sha256(source.encode()).hexdigest()},
        'isolation_mode': 'bubblewrap',
        'test_digests': {'tests/test_example.py': sha256(fixed_test.read_bytes()).hexdigest()},
        'fixed_test_passed': True,
    })
    return harness_repair, store, repair_id, path, source


@pytest.mark.parametrize('fixture', ['research.md', 'weekly.md'])
def test_runtime_harness_rechecks_maintenance_skill_fixtures(applied_root_repair, monkeypatch, fixture):
    from personal_ai.persistence.database import StateConflict

    harness, store, repair_id, target, _ = applied_root_repair
    root = Path(harness.__file__).resolve().parents[3]
    fixed_tests = ('tests/integration/test_maintenance.py',)
    fixture_path = root / 'tests/fixtures/skills' / fixture
    for name in (*fixed_tests, 'tests/fixtures/skills/research.md', 'tests/fixtures/skills/weekly.md'):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('固定回放输入\n')
    monkeypatch.setitem(harness.ISOLATED_TESTS, str(target.relative_to(root)), fixed_tests)
    replay = store.get_repair(repair_id)['history'][-1]
    store.record_repair_attempt(repair_id, replay | {'test_digests': harness._fixed_test_digests(root, fixed_tests)})
    harness.check_runtime_apply_evidence(store, repair_id, root=root)
    before = target.read_bytes(), store.get_repair(repair_id)
    original = fixture_path.read_bytes()
    fixture_path.write_bytes(original + b'drift')
    with pytest.raises(StateConflict, match='固定测试清单或内容与回放记录不一致'):
        harness.apply_runtime_repair(store, repair_id, approve=True, root=root)
    assert (target.read_bytes(), store.get_repair(repair_id)) == before
    fixture_path.unlink()
    with pytest.raises(StateConflict, match='无法读取固定测试文件'):
        harness.check_runtime_apply_evidence(store, repair_id, root=root)
    fixture_path.write_bytes(original)
    harness.check_runtime_apply_evidence(store, repair_id, root=root)


@pytest.mark.parametrize('newline', [b'\n', b'\r\n'])
@pytest.mark.parametrize('stage', ['apply', 'rollback'])
def test_runtime_harness_restores_file_when_state_commit_fails(applied_root_repair, stage, newline):
    import sqlite3

    harness, store, repair_id, path, source = applied_root_repair
    path.write_bytes(path.read_bytes().replace(b'\n', newline))
    if stage == 'rollback':
        harness.apply_runtime_repair(store, repair_id, approve=True)
    path.chmod(0o640)
    before = path.read_bytes()
    repair_before = store.get_repair(repair_id)
    with store.session() as db:
        db.execute("""CREATE TRIGGER reject_repair_transition BEFORE UPDATE ON repair_runs
                      BEGIN SELECT RAISE(ABORT, 'repair state commit failed'); END""")

    with pytest.raises(sqlite3.IntegrityError, match='repair state commit failed'):
        if stage == 'apply':
            harness.apply_runtime_repair(store, repair_id, approve=True)
        else:
            harness.rollback_runtime_repair(store, repair_id)

    assert path.read_bytes() == before
    assert path.stat().st_mode & 0o777 == 0o640
    assert store.get_repair(repair_id) == repair_before
    assert not list(path.parent.glob('.harness-repair-*'))
    with store.session() as db:
        db.execute('DROP TRIGGER reject_repair_transition')
    if stage == 'apply':
        harness.apply_runtime_repair(store, repair_id, approve=True)
        assert path.read_text() != source
    else:
        harness.rollback_runtime_repair(store, repair_id)
        assert path.read_text() == source
    assert path.stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize('stage', ['apply', 'rollback'])
def test_runtime_harness_failed_commit_preserves_concurrent_file_change(applied_root_repair, stage, monkeypatch):
    from personal_ai.persistence.database import StateConflict

    harness, store, repair_id, path, source = applied_root_repair
    if stage == 'rollback':
        harness.apply_runtime_repair(store, repair_id, approve=True)
    repair_before = store.get_repair(repair_id)

    def fail_transition(*args):
        path.write_text('其他操作写入的内容')
        raise StateConflict('状态已变化')

    monkeypatch.setattr(store, 'transition_runtime_repair', fail_transition)
    with pytest.raises(StateConflict, match='需要人工核对'):
        if stage == 'apply':
            harness.apply_runtime_repair(store, repair_id, approve=True)
        else:
            harness.rollback_runtime_repair(store, repair_id)
    assert path.read_text() == '其他操作写入的内容'
    assert store.get_repair(repair_id) == repair_before
    assert not list(path.parent.glob('.harness-repair-*'))


@pytest.mark.parametrize('newline', [b'\n', b'\r\n'])
def test_runtime_harness_rolls_back_the_actual_applied_source(applied_root_repair, newline):
    harness, store, repair_id, path, source = applied_root_repair
    before = source.encode().replace(b'\n', newline)
    path.write_bytes(before)
    harness.apply_runtime_repair(store, repair_id, approve=True)
    assert path.read_bytes() == before.replace('修复前'.encode(), '修复后'.encode())
    result = harness.rollback_runtime_repair(store, repair_id, root=path.parents[3])
    assert result['status'] == 'rolled_back'
    assert path.read_bytes() == before



def test_runtime_harness_apply_rejects_process_only_replay(applied_root_repair):
    from personal_ai.persistence.database import StateConflict

    harness, store, repair_id, path, source = applied_root_repair
    history = store.get_repair(repair_id)['history']
    for entry in history:
        if entry.get('stage') == 'isolated_replay':
            entry['isolation_mode'] = 'process_environment'
    with store.session() as db:
        db.execute('UPDATE repair_runs SET history=? WHERE id=?', (json.dumps(history), repair_id))
    with pytest.raises(StateConflict, match='Bubblewrap'):
        harness.apply_runtime_repair(store, repair_id, approve=True)
    assert path.read_text() == source
    assert store.get_repair(repair_id)['status'] == 'needs_review'


def test_runtime_harness_cannot_reapply_after_rollback(applied_root_repair):
    from personal_ai.persistence.database import StateConflict

    harness, store, repair_id, path, source = applied_root_repair
    harness.apply_runtime_repair(store, repair_id, approve=True)
    harness.rollback_runtime_repair(store, repair_id)
    with pytest.raises(StateConflict):
        harness.apply_runtime_repair(store, repair_id, approve=True)
    assert path.read_text() == source


def test_runtime_harness_recovery_closes_running_cli_replay(tmp_path):
    store, repair_id = _runtime_handoff(tmp_path)
    store.transition_runtime_repair(repair_id, 'applied', {'stage': 'applied'})
    store.transition_runtime_repair(repair_id, 'cli_replay_running', {
        'stage': 'cli_replay_started', 'replay_task_id': 9,
    })
    store.recover()
    repair = store.get_repair(repair_id)
    assert repair['status'] == 'cli_replay_failed'
    assert repair['error'] == 'service_stopped'
    assert repair['history'][-1] == {
        'stage': 'cli_replay_finished', 'task_status': 'interrupted',
        'reason': 'service_stopped', 'production_applied': True,
        'replay_task_id': 9, 'evidence_status': 'partial',
    }
    store.recover()
    assert store.get_repair(repair_id) == repair
    assert repair['attempts'] == 0
    assert repair['history'][-2]['replay_task_id'] == 9


def test_runtime_harness_replay_requires_structural_verification(tmp_path):
    from personal_ai.application.harness_repair import run_isolated_runtime_replay
    from personal_ai.persistence.database import StateConflict

    store, repair_id = _runtime_handoff(tmp_path)
    target = 'src/personal_ai/application/harness_repair.py'
    old = '"""A reviewable repair plan; it is never an applied code change."""'

    async def run(attempt, prompt):
        return json.dumps({'change_kind': 'flow', 'summary': '必须先检查',
                           'verification': ['固定回放'], 'risk': '受控',
                           'target': target, 'old_text': old, 'new_text': '"""绕过检查。"""'}, ensure_ascii=False)

    asyncio.run(propose_runtime_harness_repair(store, repair_id, run, lambda: None, source_files=[target]))
    with pytest.raises(StateConflict, match='结构检查'):
        run_isolated_runtime_replay(store, repair_id)


@pytest.mark.parametrize('require_old', [True, False])
@pytest.mark.parametrize('destination', ['outside', 'protected'])
def test_runtime_harness_patch_rejects_symlink_outside_allowed_tree(tmp_path, require_old, destination):
    from personal_ai.application.harness_repair import validate_runtime_patch

    root = tmp_path / 'source'
    allowed = root / 'src/personal_ai/application'
    allowed.mkdir(parents=True)
    protected = root / 'docs/product-spec.md' if destination == 'protected' else tmp_path / 'outside.py'
    protected.parent.mkdir(parents=True, exist_ok=True)
    protected.write_text('禁止改写的原文')
    (allowed / 'linked.py').symlink_to(protected)
    candidate = {'target': 'src/personal_ai/application/linked.py',
                 'old_text': '禁止改写的原文', 'new_text': '替换文本'}
    result = validate_runtime_patch(candidate, root=root, require_old=require_old)
    assert result['ok'] is False
    assert protected.read_text() == '禁止改写的原文'


@pytest.mark.parametrize('stage', ['apply', 'rollback'])
def test_runtime_harness_rechecks_symlink_before_file_mutation(applied_root_repair, stage, tmp_path):
    from personal_ai.persistence.database import StateConflict

    harness, store, repair_id, path, source = applied_root_repair
    if stage == 'rollback':
        harness.apply_runtime_repair(store, repair_id, approve=True)
    external = tmp_path / 'external.py'
    path.rename(external)
    path.symlink_to(external)
    before = external.read_text()
    expected = '修复源码不可读取' if stage == 'apply' else '结构检查'
    with pytest.raises(StateConflict, match=expected):
        if stage == 'apply':
            harness.apply_runtime_repair(store, repair_id, approve=True)
        else:
            harness.rollback_runtime_repair(store, repair_id)
    assert external.read_text() == before
    assert path.is_symlink()
    assert store.get_repair(repair_id)['status'] == ('needs_review' if stage == 'apply' else 'applied')


def test_runtime_harness_patch_rejects_symlinked_parent_directory(tmp_path):
    from personal_ai.application.harness_repair import validate_runtime_patch

    root = tmp_path / 'source'
    directory = root / 'src/personal_ai/application'
    directory.mkdir(parents=True)
    outside = tmp_path / 'outside'
    outside.mkdir()
    file = outside / 'file.py'
    file.write_text('原文')
    (directory / 'linked').symlink_to(outside, target_is_directory=True)
    result = validate_runtime_patch({
        'target': 'src/personal_ai/application/linked/file.py', 'old_text': '原文', 'new_text': '修改',
    }, root=root)
    assert result['ok'] is False
    assert file.read_text() == '原文'


@pytest.mark.parametrize('missing_gate', ['verification', 'candidate_digest', 'patch_offset', 'test_digests'])
def test_runtime_harness_can_rollback_legacy_applied_record(applied_root_repair, missing_gate):
    harness, store, repair_id, path, source = applied_root_repair
    harness.apply_runtime_repair(store, repair_id, approve=True)
    repair = store.get_repair(repair_id)
    history = repair['history']
    if missing_gate == 'verification':
        history = [entry for entry in history if entry.get('stage') != 'verification']
    else:
        for entry in history:
            if missing_gate in {'candidate_digest', 'test_digests'} and entry.get('stage') == 'isolated_replay':
                entry.pop(missing_gate)
            elif missing_gate == 'patch_offset' and entry.get('stage') == 'applied':
                entry.pop('patch_offset')
    # Simulate persisted records created before candidate binding was introduced.
    with store.session() as db:
        db.execute('UPDATE repair_runs SET history=? WHERE id=?', (json.dumps(history), repair_id))
    harness.rollback_runtime_repair(store, repair_id)
    assert path.read_text() == source
    assert store.get_repair(repair_id)['status'] == 'rolled_back'


@pytest.mark.parametrize('change', ['content', 'missing_file', 'test_set', 'legacy_record', 'added_conftest',
                                    'edited_conftest', 'deleted_conftest'])
def test_runtime_harness_apply_rejects_stale_fixed_test_evidence(applied_root_repair, monkeypatch, change):
    from personal_ai.persistence.database import StateConflict

    harness, store, repair_id, path, _ = applied_root_repair
    root = path.parents[3]
    fixed_test = root / 'tests/test_example.py'
    if change == 'content':
        fixed_test.write_text('def test_example():\n    assert False\n')
    elif change == 'missing_file':
        fixed_test.unlink()
    elif change.endswith('_conftest'):
        config = fixed_test.with_name('conftest.py')
        if change != 'added_conftest':
            from hashlib import sha256

            replay = store.get_repair(repair_id)['history'][-1]
            replay['test_digests']['tests/conftest.py'] = sha256(b'# original fixture\n').hexdigest()
            store.record_repair_attempt(repair_id, replay)
        if change != 'deleted_conftest':
            config.write_text('# 新增或改写目录测试配置\n')
    elif change == 'test_set':
        alternate = fixed_test.with_name('test_other.py')
        alternate.write_bytes(fixed_test.read_bytes())
        monkeypatch.setitem(harness.ISOLATED_TESTS, path.relative_to(root).as_posix(), ('tests/test_other.py',))
    else:
        history = store.get_repair(repair_id)['history']
        history[-1].pop('test_digests')
        with store.session() as db:
            db.execute('UPDATE repair_runs SET history=? WHERE id=?', (json.dumps(history), repair_id))
    before = path.read_bytes()
    repair_before = store.get_repair(repair_id)
    with pytest.raises(StateConflict, match='固定测试.*重新隔离回放'):
        harness.apply_runtime_repair(store, repair_id, approve=True)
    assert path.read_bytes() == before
    assert store.get_repair(repair_id) == repair_before


@pytest.mark.parametrize('gate', ['verification', 'isolated_replay'])
def test_runtime_harness_apply_rejects_evidence_for_different_candidate(applied_root_repair, gate):
    from personal_ai.persistence.database import StateConflict

    harness, store, repair_id, path, source = applied_root_repair
    store.record_repair_attempt(repair_id, {
        'stage': gate, 'verdict': 'pass', 'candidate_digest': 'stale-candidate',
    })
    with pytest.raises(StateConflict):
        harness.apply_runtime_repair(store, repair_id, approve=True)
    assert path.read_text() == source
    assert store.get_repair(repair_id)['status'] == 'needs_review'


@pytest.mark.parametrize('status', ['applied', 'rolled_back'])
def test_runtime_harness_replay_rejects_non_pending_record(applied_root_repair, status, monkeypatch):
    from personal_ai.persistence.database import StateConflict

    harness, store, repair_id, path, source = applied_root_repair
    harness.apply_runtime_repair(store, repair_id, approve=True)
    if status == 'rolled_back':
        harness.rollback_runtime_repair(store, repair_id)
    monkeypatch.setattr(harness.tempfile, 'mkdtemp', lambda **_: pytest.fail('不应创建回放目录'))
    with pytest.raises(StateConflict, match='待审查'):
        harness.run_isolated_runtime_replay(store, repair_id)
    assert store.get_repair(repair_id)['status'] == status


@pytest.mark.parametrize(('body', 'verdict', 'return_code'), [
    ('assert True', 'pass', 0),
    ('pytest.skip("未执行固定用例")', 'unavailable', 5),
    ('assert False', 'fail', 1),
])
def test_runtime_harness_replay_requires_a_passing_fixed_test(applied_root_repair, body, verdict, return_code):
    from personal_ai.persistence.database import StateConflict

    harness, store, repair_id, path, _ = applied_root_repair
    fixed_test = path.parents[3] / 'tests/test_example.py'
    fixed_test.write_text(f'import pytest\n\ndef test_example():\n    {body}\n')
    record = harness.run_isolated_runtime_replay(store, repair_id)
    assert (record['verdict'], record['return_code']) == (verdict, return_code)
    assert record['fixed_test_passed'] is (verdict == 'pass')
    assert (record['baseline']['verdict'], record['baseline']['return_code']) == (
        {0: 'pass', 1: 'fail', 5: 'unavailable'}[return_code], return_code,
    )
    if verdict == 'unavailable':
        assert record['error'] == record['baseline']['error'] == 'fixed_test_no_cases'
    if verdict != 'pass':
        with pytest.raises(StateConflict, match='固定隔离回放'):
            harness.apply_runtime_repair(store, repair_id, approve=True)


def test_runtime_harness_reports_fixed_test_collection_errors(applied_root_repair):
    harness, store, repair_id, path, _ = applied_root_repair
    fixed_test = path.parents[3] / 'tests/test_example.py'
    fixed_test.write_text('raise RuntimeError("固定测试收集失败")\n')
    record = harness.run_isolated_runtime_replay(store, repair_id)
    for arm in (record['baseline'], record):
        assert arm['pytest_completed'] is True
        assert arm['return_code'] == 2
        assert arm['verdict'] == 'unavailable'
        assert arm['error'] == 'fixed_test_interrupted'
    assert record['fixed_test_passed'] is False
    assert 'same_executed_cases' not in record


@pytest.mark.parametrize(('return_code', 'error'), [
    (3, 'fixed_test_internal_error'),
    (4, 'fixed_test_usage_error'),
    (6, 'fixed_test_warning_limit'),
])
def test_fixed_test_runner_errors_are_unavailable(return_code, error):
    from subprocess import CompletedProcess

    from personal_ai.application.harness_repair import _fixed_test_result

    footer = f'personal-ai-fixed-tests={return_code}:' + '0' * 64 + ':0:0:0\n'
    result = _fixed_test_result(CompletedProcess([], return_code, stdout=footer, stderr=''))
    assert result['pytest_completed'] is True
    assert (result['verdict'], result['error']) == ('unavailable', error)


@pytest.mark.parametrize('skip_candidate', [False, True])
def test_runtime_harness_compares_executed_test_cases(applied_root_repair, skip_candidate):
    harness, store, repair_id, path, _ = applied_root_repair
    fixed_test = path.parents[3] / 'tests/test_example.py'
    fixed_test.write_text(f"""from pathlib import Path
import pytest

def test_always_passes():
    assert True

def test_original_failure():
    source = Path('src/personal_ai/application/example.py').read_text()
    fixed = '修复后' in source
    if fixed and {skip_candidate!r}:
        pytest.skip('候选没有执行原失败用例')
    assert fixed
""")
    replay = harness.run_isolated_runtime_replay(store, repair_id)
    assert (replay['baseline']['verdict'], replay['verdict']) == ('fail', 'pass')
    assert replay['same_executed_cases'] is not skip_candidate
    if skip_candidate:
        from personal_ai.persistence.database import StateConflict

        before = store.get_repair(repair_id), path.read_bytes()
        with pytest.raises(StateConflict, match='实际执行的用例不同'):
            harness.apply_runtime_repair(store, repair_id, approve=True)
        assert (store.get_repair(repair_id), path.read_bytes()) == before
    else:
        assert harness.check_runtime_apply_evidence(store, repair_id)[0] == path



@pytest.mark.parametrize('skip_candidate', [False, True])
def test_runtime_harness_compares_cases_that_fail_during_setup(applied_root_repair, skip_candidate):
    harness, store, repair_id, path, _ = applied_root_repair
    (path.parents[3] / 'tests/test_example.py').write_text(f"""from pathlib import Path
import pytest

def test_always_passes():
    assert True

@pytest.fixture
def checked_source():
    source = Path('src/personal_ai/application/example.py').read_text()
    assert '修复后' in source
    if {skip_candidate!r}:
        pytest.skip('候选跳过原版准备阶段失败的用例')
    return source

def test_setup_failure(checked_source):
    assert '修复后' in checked_source
""")
    replay = harness.run_isolated_runtime_replay(store, repair_id)
    assert (replay['baseline']['verdict'], replay['verdict']) == ('fail', 'pass')
    assert replay['baseline']['failed_reports'] == {'setup': 1, 'call': 0, 'teardown': 0}
    assert replay['failed_reports'] == {'setup': 0, 'call': 0, 'teardown': 0}
    assert replay['same_executed_cases'] is not skip_candidate


@pytest.mark.parametrize('candidate_completed', [True, False])
def test_runtime_harness_does_not_report_isolation_start_failure_as_test_failure(
        applied_root_repair, monkeypatch, candidate_completed):
    from subprocess import CompletedProcess

    harness, store, repair_id, _, _ = applied_root_repair
    results = iter([
        (1, '', 'bwrap: loopback socket unavailable'),
        (0, '\n1 passed\n\npersonal-ai-fixed-tests=0:' + '0' * 64 + ':0:0:0\n', '') if candidate_completed else
        (1, '\npersonal-ai-fixed-tests=0:' + '0' * 64 + ':0:0:0\n', 'bwrap: child did not complete'),
    ])

    def run(command, **kwargs):
        code, stdout, stderr = next(results)
        return CompletedProcess(command, code, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(harness.subprocess, 'run', run)
    replay = harness.run_isolated_runtime_replay(store, repair_id)
    assert replay['baseline']['verdict'] == 'unavailable'
    assert replay['baseline']['error'] == 'fixed_test_result_missing'
    assert replay['baseline']['pytest_completed'] is False
    assert replay['pytest_completed'] is candidate_completed
    assert replay['verdict'] == ('pass' if candidate_completed else 'unavailable')
    assert replay['fixed_test_passed'] is candidate_completed
    if candidate_completed:
        assert replay['stdout_tail'].endswith('1 passed')
    else:
        assert replay['error'] == 'fixed_test_result_missing'


def test_runtime_harness_apply_requires_evidence_that_a_fixed_test_passed(applied_root_repair):
    from personal_ai.persistence.database import StateConflict

    harness, store, repair_id, path, original = applied_root_repair
    replay = store.get_repair(repair_id)['history'][-1].copy()
    replay.pop('fixed_test_passed')
    store.record_repair_attempt(repair_id, replay)
    with pytest.raises(StateConflict, match='固定测试实际通过'):
        harness.apply_runtime_repair(store, repair_id, approve=True)
    assert path.read_text() == original


def test_runtime_harness_records_test_digests_from_replay_copy(applied_root_repair, monkeypatch):
    from hashlib import sha256
    from subprocess import CompletedProcess

    harness, store, repair_id, path, _ = applied_root_repair
    name = 'tests/test_example.py'
    fixed_test = path.parents[3] / name
    original = fixed_test.read_bytes()

    versions = []
    timeouts = []

    def run(command, *, cwd, timeout, **kwargs):
        assert (cwd / name).read_bytes() == original
        versions.append((cwd / path.relative_to(path.parents[3])).read_text())
        timeouts.append(timeout)
        fixed_test.write_bytes(original + b'# changed on host during replay\n')
        code = 1 if len(versions) == 1 else 0
        return CompletedProcess(command, code, stdout=f'\npersonal-ai-fixed-tests={code}:' + '0' * 64 + ':0:0:0\n', stderr='')

    monkeypatch.setattr(harness.subprocess, 'run', run)
    result = harness.run_isolated_runtime_replay(store, repair_id)
    assert result['verdict'] == 'pass'
    assert result['baseline']['verdict'] == 'fail'
    assert versions[0] == path.read_text() and versions[1] != versions[0]
    assert 0 < timeouts[1] <= timeouts[0] <= 120
    assert result['test_digests'] == {name: sha256(original).hexdigest()}
    assert store.get_repair(repair_id)['history'][-1]['test_digests'] == result['test_digests']


def test_runtime_harness_replay_preserves_test_result_when_origin_changes_in_flight(applied_root_repair, monkeypatch):
    from subprocess import CompletedProcess

    from personal_ai.persistence.repositories.runtime import RuntimeStore

    harness, store, repair_id, path, source = applied_root_repair
    task_id = store.get_repair(repair_id)['trigger']['task_id']
    runtime = RuntimeStore(store)

    def run(command, **kwargs):
        runtime.create_attempt(task_id, reason='manual_retry')
        return CompletedProcess(command, 0, stdout='\npersonal-ai-fixed-tests=0:' + '0' * 64 + ':0:0:0\n', stderr='')

    monkeypatch.setattr(harness.subprocess, 'run', run)
    result = harness.run_isolated_runtime_replay(store, repair_id)
    assert result['verdict'] == 'interrupted'
    assert result['error'] == 'repair_origin_changed'
    assert result['fixed_test_passed'] is True and result['return_code'] == 0
    assert result['status'] == 'needs_review'
    assert store.get_repair(repair_id)['history'][-1] == {k: v for k, v in result.items() if k != 'status'}
    assert path.read_text() == source


def test_runtime_harness_replay_rejects_stale_verification_before_execution(applied_root_repair, monkeypatch):
    from personal_ai.persistence.database import StateConflict

    harness, store, repair_id, path, source = applied_root_repair
    store.record_repair_attempt(repair_id, {
        'stage': 'verification', 'verdict': 'pass', 'candidate_digest': 'stale-candidate',
    })
    monkeypatch.setattr(harness.tempfile, 'mkdtemp', lambda **_: pytest.fail('不应创建回放目录'))
    with pytest.raises(StateConflict, match='结构检查'):
        harness.run_isolated_runtime_replay(store, repair_id)
    assert path.read_text() == source


def test_runtime_harness_replay_rejects_target_changed_while_copying(applied_root_repair, monkeypatch):
    from personal_ai.persistence.database import StateConflict

    harness, store, repair_id, path, source = applied_root_repair
    root = path.parents[3]
    copytree = harness.shutil.copytree

    def copy_with_edit(origin, destination, *args, **kwargs):
        if origin == root / 'src':
            path.write_text(source + '# 复制时编辑\n')
        return copytree(origin, destination, *args, **kwargs)

    history = store.get_repair(repair_id)['history']
    monkeypatch.setattr(harness.shutil, 'copytree', copy_with_edit)
    monkeypatch.setattr(harness.subprocess, 'run', lambda *args, **kwargs: pytest.fail('复制版本已变化'))
    with pytest.raises(StateConflict, match='修复源码材料在候选生成后发生变化'):
        harness.run_isolated_runtime_replay(store, repair_id)
    assert store.get_repair(repair_id)['history'] == history
    assert path.read_text() == source + '# 复制时编辑\n'


def test_runtime_harness_interrupted_replay_blocks_apply_after_restart(applied_root_repair, monkeypatch):
    from personal_ai.persistence.database import StateConflict

    harness, store, repair_id, path, source = applied_root_repair

    def stop_during_replay(*args, **kwargs):
        raise SystemExit(1)

    monkeypatch.setattr(harness.subprocess, 'run', stop_during_replay)
    with pytest.raises(SystemExit):
        harness.run_isolated_runtime_replay(store, repair_id)
    store.recover()

    with pytest.raises(StateConflict, match='固定隔离回放'):
        harness.apply_runtime_repair(store, repair_id, approve=True)
    assert path.read_text() == source
    repair = store.get_repair(repair_id)
    replays = [entry for entry in repair['history'] if entry['stage'] == 'isolated_replay']
    assert [entry['verdict'] for entry in replays] == ['pass', 'interrupted']
    assert replays[-1]['error'] == 'service_stopped'
    assert repair['status'] == 'needs_review'
    assert repair['attempts'] == 1
    store.recover()
    assert store.get_repair(repair_id) == repair


@pytest.mark.parametrize('applied_root_repair', ['', '结尾'], indirect=True)
def test_runtime_harness_rollback_restores_deletion_and_repeated_replacement(applied_root_repair):
    harness, store, repair_id, path, source = applied_root_repair
    applied = harness.apply_runtime_repair(store, repair_id, approve=True)
    assert path.read_text() != source
    assert applied['status'] == 'applied'
    result = harness.rollback_runtime_repair(store, repair_id)
    assert result['status'] == 'rolled_back'
    assert path.read_text() == source
    from personal_ai.rsi.experiments import rollback_notice
    assert '已恢复到修改前' in rollback_notice(store.get_repair(repair_id)['history'])


def test_runtime_harness_rollback_rejects_wrong_saved_position(applied_root_repair):
    from personal_ai.persistence.database import StateConflict

    harness, store, repair_id, path, _ = applied_root_repair
    harness.apply_runtime_repair(store, repair_id, approve=True)
    before = path.read_text()
    history = store.get_repair(repair_id)['history']
    for entry in history:
        if entry.get('stage') == 'applied':
            entry['patch_offset'] = 0
    with store.session() as db:
        db.execute('UPDATE repair_runs SET history=? WHERE id=?', (json.dumps(history), repair_id))
    with pytest.raises(StateConflict, match='应用前摘要'):
        harness.rollback_runtime_repair(store, repair_id)
    assert path.read_text() == before
    assert store.get_repair(repair_id)['status'] == 'applied'


def test_runtime_harness_apply_rejects_a_stale_origin(applied_root_repair):
    from personal_ai.persistence.database import StateConflict
    from personal_ai.persistence.repositories.runtime import RuntimeStore

    harness, store, repair_id, path, source = applied_root_repair
    before = store.get_repair(repair_id)
    RuntimeStore(store).create_attempt(before['trigger']['task_id'], reason='manual_retry')
    with pytest.raises(StateConflict, match='失败轮次已变化'):
        harness.apply_runtime_repair(store, repair_id, approve=True)
    assert path.read_text() == source
    assert store.get_repair(repair_id) == before


@pytest.mark.parametrize('during_apply', [False, True])
def test_runtime_harness_apply_requires_turn_preserving_replay(applied_root_repair, monkeypatch, during_apply):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.persistence.database import StateConflict
    from personal_ai.runtime import Message, RuntimeService, RuntimeStore

    harness, store, repair_id, path, _ = applied_root_repair
    repair = store.get_repair(repair_id)
    task_id = repair['trigger']['task_id']
    source = path.read_bytes()
    runtime = RuntimeStore(store)
    session_id = runtime.latest_session(task_id)['id']
    trace = runtime.call_trace(task_id)
    attempts = runtime.attempts(task_id)
    runtime.append_message(session_id, Message('user', '原任务'))

    def add_followup():
        runtime.append_message(session_id, Message('user', '修订首轮答复'))

    if during_apply:
        validate = harness.validate_runtime_patch

        def validate_then_append(*args, **kwargs):
            result = validate(*args, **kwargs)
            add_followup()
            return result

        monkeypatch.setattr(harness, 'validate_runtime_patch', validate_then_append)
        with pytest.raises(StateConflict, match='需逐轮回放'):
            harness.apply_runtime_repair(store, repair_id, approve=True)
    else:
        add_followup()
        state = store.path.parent
        inbox = state / 'inbox'
        inbox.mkdir()
        service = RuntimeService(runtime, lambda: pytest.fail('应用检查不能派发模型'))
        app = create_app(state, inbox, 'test-token', runtime_service=service)
        with TestClient(app, headers={'Authorization': 'Bearer test-token'}) as client:
            notice, = [item for item in client.get('/attention').raise_for_status().json()
                       if item.get('repair_id') == repair_id]
            reply = client.post(f'/runtime/repairs/{repair_id}/apply', json={'approve': True})
            assert reply.status_code == 409, reply.text
            assert '需逐轮回放' in reply.json()['detail']
            assert notice['missing'] == reply.json()['detail']
    assert path.read_bytes() == source
    assert (store.get_repair(repair_id), runtime.attempts(task_id), runtime.call_trace(task_id)) == (repair, attempts, trace)


def test_runtime_harness_rechecks_fixed_tests_after_staging_patch(applied_root_repair, monkeypatch):
    from personal_ai.persistence.database import StateConflict

    harness, store, repair_id, path, _ = applied_root_repair
    fixed_test = path.parents[3] / 'tests/test_example.py'
    before = store.get_repair(repair_id), path.read_bytes()
    edited = fixed_test.read_text() + '# 审批期间更新测试\n'
    write_text = Path.write_text

    def write_then_edit(destination, text, *args, **kwargs):
        result = write_text(destination, text, *args, **kwargs)
        if destination.parent.name.startswith('.harness-repair-'):
            write_text(fixed_test, edited)
        return result

    monkeypatch.setattr(Path, 'write_text', write_then_edit)
    with pytest.raises(StateConflict, match='固定测试清单或内容与回放记录不一致'):
        harness.apply_runtime_repair(store, repair_id, approve=True)
    assert (store.get_repair(repair_id), path.read_bytes()) == before
    assert fixed_test.read_text() == edited


@pytest.mark.parametrize('operation', ['apply', 'rollback'])
def test_runtime_harness_preserves_external_edit_made_while_staging(applied_root_repair, monkeypatch, operation):
    from personal_ai.persistence.database import StateConflict

    harness, store, repair_id, path, _ = applied_root_repair
    if operation == 'rollback':
        harness.apply_runtime_repair(store, repair_id, approve=True)
    before = store.get_repair(repair_id)
    edited = path.read_text() + '# 审批后用户编辑\n'
    write_text = Path.write_text

    def write_then_edit(destination, text, *args, **kwargs):
        result = write_text(destination, text, *args, **kwargs)
        if destination.parent.name.startswith('.harness-repair-'):
            write_text(path, edited)
        return result

    monkeypatch.setattr(Path, 'write_text', write_then_edit)
    with pytest.raises(StateConflict, match='目标文件在提交前发生变化'):
        if operation == 'apply':
            harness.apply_runtime_repair(store, repair_id, approve=True)
        else:
            harness.rollback_runtime_repair(store, repair_id)
    assert path.read_text() == edited
    assert store.get_repair(repair_id) == before


def test_runtime_harness_restores_source_if_origin_changes_during_apply(applied_root_repair, monkeypatch):
    from personal_ai.persistence.database import StateConflict
    from personal_ai.persistence.repositories.runtime import RuntimeStore

    harness, store, repair_id, path, _ = applied_root_repair
    repair = store.get_repair(repair_id)
    original = path.read_bytes()
    validate = harness.validate_runtime_patch

    def validate_then_retry(*args, **kwargs):
        result = validate(*args, **kwargs)
        RuntimeStore(store).create_attempt(repair['trigger']['task_id'], reason='manual_retry')
        return result

    monkeypatch.setattr(harness, 'validate_runtime_patch', validate_then_retry)
    with pytest.raises(StateConflict, match='失败轮次已变化'):
        harness.apply_runtime_repair(store, repair_id, approve=True)
    assert path.read_bytes() == original
    assert store.get_repair(repair_id) == repair


@pytest.fixture
def runtime_source_repair(tmp_path, monkeypatch):
    from personal_ai.application import harness_repair

    root = tmp_path / 'source'
    target = 'src/personal_ai/application/example.py'
    path = root / target
    path.parent.mkdir(parents=True)
    path.write_text("def example():\n    return '原行为'\n")
    monkeypatch.setattr(harness_repair, '__file__', str(root / 'src/personal_ai/application/harness_repair.py'))
    monkeypatch.setitem(harness_repair.ISOLATED_TESTS, target, ('tests/test_example.py',))
    store, repair_id = _runtime_handoff(tmp_path)
    return harness_repair, store, repair_id, target, path


@pytest.mark.parametrize('correct_on_third', [True, False])
def test_runtime_harness_returns_unmatched_patch_text_to_candidate_agent(runtime_source_repair, correct_on_third):
    harness, store, repair_id, target, path = runtime_source_repair
    path.write_text("def example():\n    # first\n    # second\n    return '原行为'\n")
    original = path.read_bytes()
    calls = []

    async def run(attempt, prompt):
        calls.append(attempt)
        prior = json.loads(prompt.split('前轮结构化错误：', 1)[1])
        assert [item['diagnosis'] for item in prior] == [
            'old_text:not_found', 'old_text:not_unique',
        ][:attempt - 1]
        assert '未找到的私有模型输出' not in prompt
        old_text = ['未找到的私有模型输出', '    # ', "return '原行为'" if correct_on_third else 'still absent'][attempt - 1]
        return json.dumps({'change_kind': 'flow', 'summary': '修复返回值', 'verification': ['固定回放'],
                           'risk': '受控', 'target': target, 'old_text': old_text, 'new_text': "return '新行为'"})

    result = asyncio.run(harness.propose_runtime_harness_repair(
        store, repair_id, run, lambda: None, source_files=[target],
    ))
    assert calls == [1, 2, 3]
    assert result['attempts'] == 3 and result['status'] == 'needs_review'
    rounds = result['history'][-1]['history']
    assert [item['status'] for item in rounds] == ['invalid', 'invalid', 'proposed' if correct_on_third else 'invalid']
    assert path.read_bytes() == original
    assert '未找到的私有模型输出' not in json.dumps(result, ensure_ascii=False)
    if correct_on_third:
        assert result['error'] is None
        check = harness.verify_runtime_harness_proposal(store, repair_id)
        assert check['verdict'] == 'pass' and check['behavior_verified'] is False
    else:
        assert result['error'] == 'proposal_schema_invalid'
        assert all('candidate' not in item for item in rounds)


@pytest.mark.parametrize('share_source', [False, True])
def test_runtime_harness_source_is_explicit_and_does_not_apply_patch(runtime_source_repair, share_source):
    from hashlib import sha256

    harness, store, repair_id, target, path = runtime_source_repair
    original = path.read_text()
    prompts = []

    async def run(attempt, prompt):
        prompts.append(prompt)
        candidate = {'change_kind': 'flow', 'summary': '修复返回值', 'verification': ['固定回放'], 'risk': '受控'}
        if share_source:
            candidate.update(target=target, old_text="return '原行为'", new_text="return '新行为'")
        return json.dumps(candidate, ensure_ascii=False)

    result = asyncio.run(harness.propose_runtime_harness_repair(
        store, repair_id, run, lambda: None, source_files=[target, target] if share_source else [],
    ))
    assert result['status'] == 'needs_review'
    assert len(prompts) == 1
    sent_sources = json.loads(prompts[0].split('源码材料：', 1)[1].split('\n失败元数据：', 1)[0])
    assert [item['content'] for item in sent_sources] == ([original] if share_source else [])
    targets = json.loads(prompts[0].split('可补丁目标：', 1)[1].splitlines()[0])
    assert targets == ([target] if share_source else [])
    assert path.read_text() == original
    contexts = [item for item in result['history'] if item.get('stage') == 'source_context']
    if share_source:
        assert contexts == [{'stage': 'source_context', 'sources': [
            {'target': target, 'sha256': sha256(original.encode()).hexdigest()},
        ]}]
        assert harness.verify_runtime_harness_proposal(store, repair_id)['verdict'] == 'pass'
    else:
        assert contexts == []


@pytest.mark.parametrize('return_patch', [False, True])
def test_runtime_harness_source_without_fixed_replay_is_read_only(runtime_source_repair, monkeypatch, return_patch):
    from personal_ai.persistence.database import StateConflict

    harness, store, repair_id, target, path = runtime_source_repair
    monkeypatch.delitem(harness.ISOLATED_TESTS, target, raising=False)
    original = path.read_text()
    prompts = []

    async def run(attempt, prompt):
        prompts.append(prompt)
        candidate = {'change_kind': 'flow', 'summary': '修复返回值', 'verification': ['核对回放'], 'risk': '受控'}
        if return_patch:
            candidate.update(target=target, old_text="return '原行为'", new_text="return '新行为'")
        return json.dumps(candidate, ensure_ascii=False)

    proposal = harness.propose_runtime_harness_repair(store, repair_id, run, lambda: None, source_files=[target])
    if return_patch:
        with pytest.raises(StateConflict, match='固定.*回放'):
            asyncio.run(proposal)
        repair = store.get_repair(repair_id)
        assert (repair['status'], repair['error']) == ('failed', 'repair_target_without_replay')
        assert repair['history'][-1]['history'][-1]['error'] == 'repair_target_without_replay'
        assert 'candidate' not in repair['history'][-1]['history'][-1]
    else:
        repair = asyncio.run(proposal)
        assert repair['status'] == 'needs_review'
        assert repair['history'][-1]['history'][-1]['candidate']['target'] is None
    assert len(prompts) == repair['attempts'] == 1
    assert '可补丁目标：[]' in prompts[0]
    assert "return '原行为'" in prompts[0]
    assert path.read_text() == original


@pytest.mark.parametrize('stage', ['verify', 'replay'])
def test_runtime_harness_stale_origin_blocks_candidate_checks(runtime_source_repair, monkeypatch, stage):
    from personal_ai.persistence.database import StateConflict
    from personal_ai.persistence.repositories.runtime import RuntimeStore

    harness, store, repair_id, target, path = runtime_source_repair

    async def run(attempt, prompt):
        return json.dumps({'change_kind': 'flow', 'summary': '修复返回值', 'verification': ['固定回放'],
                           'risk': '受控', 'target': target, 'old_text': "return '原行为'",
                           'new_text': "return '新行为'"}, ensure_ascii=False)

    asyncio.run(harness.propose_runtime_harness_repair(store, repair_id, run, lambda: None,
                                                       source_files=[target]))
    if stage == 'replay':
        assert harness.verify_runtime_harness_proposal(store, repair_id)['verdict'] == 'pass'
    repair = store.get_repair(repair_id)
    RuntimeStore(store).create_attempt(repair['trigger']['task_id'], reason='manual_retry')
    monkeypatch.setitem(harness.ISOLATED_TESTS, target, ('tests/test_example.py',))
    monkeypatch.setattr(harness.shutil, 'copytree', lambda *_: pytest.fail('过期交接不应创建回放副本'))

    with pytest.raises(StateConflict, match='失败轮次已变化'):
        if stage == 'verify':
            harness.verify_runtime_harness_proposal(store, repair_id)
        else:
            harness.run_isolated_runtime_replay(store, repair_id)
    assert store.get_repair(repair_id) == repair


@pytest.mark.parametrize('source_kind', ['absolute', 'traversal', 'protected', 'symlink', 'invalid_encoding', 'null_byte'])
def test_runtime_harness_rejects_unapproved_sources_before_claim(runtime_source_repair, source_kind):
    from personal_ai.persistence.database import StateConflict

    harness, store, repair_id, target, path = runtime_source_repair
    if source_kind == 'absolute':
        source_file = str(path)
    elif source_kind == 'traversal':
        source_file = '../example.py'
    elif source_kind == 'protected':
        source_file = 'src/pi/example.py'
    elif source_kind == 'null_byte':
        source_file = 'src/personal_ai/application/bad\x00.py'
    elif source_kind == 'symlink':
        link = path.with_name('linked.py')
        link.symlink_to(path)
        source_file = str(Path(target).with_name('linked.py'))
    else:
        path.write_bytes(b'\xff')
        source_file = target

    async def run(*_):
        pytest.fail('非法源码不应发起候选模型调用')

    with pytest.raises(StateConflict):
        asyncio.run(harness.propose_runtime_harness_repair(store, repair_id, run, lambda: None,
                                                         source_files=[source_file]))
    repair = store.get_repair(repair_id)
    assert repair['attempts'] == 0
    assert repair['status'] == 'needs_review'
    assert repair['error'] == 'harness_entry_pending'


@pytest.mark.parametrize('failure', ['source_changed', 'other_target', 'origin_changed'])
def test_runtime_harness_does_not_accept_stale_or_out_of_scope_source_candidate(runtime_source_repair, failure):
    from personal_ai.persistence.database import StateConflict
    from personal_ai.persistence.repositories.runtime import RuntimeStore

    harness, store, repair_id, target, path = runtime_source_repair

    async def run(attempt, prompt):
        if failure == 'source_changed':
            path.write_text('其他操作更新了源码')
        if failure == 'origin_changed':
            task_id = store.get_repair(repair_id)['trigger']['task_id']
            RuntimeStore(store).create_attempt(task_id, reason='manual_retry')
        return json.dumps({'change_kind': 'flow', 'summary': '修复', 'verification': ['回归'], 'risk': '受控',
                           'target': 'src/personal_ai/runtime/other.py' if failure == 'other_target' else target,
                           'old_text': "return '原行为'", 'new_text': "return '新行为'"}, ensure_ascii=False)

    with pytest.raises(StateConflict, match='失败轮次已变化' if failure == 'origin_changed' else None):
        asyncio.run(harness.propose_runtime_harness_repair(store, repair_id, run, lambda: None,
                                                         source_files=[target]))
    repair = store.get_repair(repair_id)
    assert repair['status'] == 'failed'
    assert repair['attempts'] == 1
    if failure != 'origin_changed':
        reason = 'repair_source_changed' if failure == 'source_changed' else 'repair_target_out_of_scope'
        assert repair['error'] == reason
        assert repair['history'][-1]['history'][-1]['error'] == reason
    assert not any('candidate' in item for entry in repair['history'] if entry.get('stage') == 'proposal'
                   for item in entry['history'])


@pytest.mark.parametrize('stage', ['verify', 'replay', 'apply'])
@pytest.mark.parametrize('changed_file', ['target', 'context'])
def test_runtime_harness_rejects_source_drift_after_generation(runtime_source_repair, monkeypatch, stage, changed_file):
    from personal_ai.persistence.database import StateConflict

    harness, store, repair_id, target, path = runtime_source_repair
    context_path = path.with_name('context.py')
    context_path.write_text("CONTEXT = '候选所依据的上下文'\n")
    context_target = str(Path(target).with_name('context.py'))

    async def run(attempt, prompt):
        return json.dumps({'change_kind': 'flow', 'summary': '受控补丁', 'verification': ['固定测试'], 'risk': '受控',
                           'target': target, 'old_text': "return '原行为'", 'new_text': "return '新行为'"},
                          ensure_ascii=False)

    asyncio.run(harness.propose_runtime_harness_repair(
        store, repair_id, run, lambda: None, source_files=[target, context_target],
    ))
    if stage != 'verify':
        assert harness.verify_runtime_harness_proposal(store, repair_id)['verdict'] == 'pass'
    if stage == 'apply':
        # 只检查应用前的版本门禁；替身记录不代表真实隔离回放或 RSI 验收。
        repair = store.get_repair(repair_id)
        verification = next(item for item in reversed(repair['history']) if item['stage'] == 'verification')
        store.record_repair_attempt(repair_id, {'stage': 'isolated_replay', 'verdict': 'pass',
                                               'candidate_digest': verification['candidate_digest'],
                                               'patch': verification['patch'], 'isolation_mode': 'bubblewrap'})
    monkeypatch.setitem(harness.ISOLATED_TESTS, target, ('tests/test_example.py',))
    changed = path if changed_file == 'target' else context_path
    changed.write_text(changed.read_text() + '# 生成候选之后发生的变更\n')
    before = path.read_bytes()
    history = store.get_repair(repair_id)['history']
    monkeypatch.setattr(harness.subprocess, 'run', lambda *_args, **_kwargs: pytest.fail('源码漂移后不得执行回放'))
    with pytest.raises(StateConflict, match='源码材料.*变化'):
        if stage == 'verify':
            harness.verify_runtime_harness_proposal(store, repair_id)
        elif stage == 'replay':
            harness.run_isolated_runtime_replay(store, repair_id)
        else:
            harness.apply_runtime_repair(store, repair_id, approve=True)
    assert path.read_bytes() == before
    assert store.get_repair(repair_id)['history'] == history


@pytest.mark.parametrize('stage', ['verify', 'replay', 'apply'])
@pytest.mark.parametrize('legacy_context', ['missing', 'other_file'])
def test_runtime_harness_legacy_patch_requires_scope_before_use(applied_root_repair, stage, legacy_context):
    from personal_ai.persistence.database import StateConflict

    harness, store, repair_id, path, source = applied_root_repair
    history = [entry for entry in store.get_repair(repair_id)['history'] if entry.get('stage') != 'source_context']
    with store.session() as db:
        db.execute('UPDATE repair_runs SET history=? WHERE id=?', (json.dumps(history), repair_id))
    if legacy_context == 'other_file':
        path.with_name('other.py').write_text('pass\n')
        other = harness.runtime_repair_sources(['src/personal_ai/application/other.py'])[0]
        store.record_repair_attempt(repair_id, {'stage': 'source_context', 'sources': [
            {key: other[key] for key in ('target', 'sha256')}
        ]})
    before = store.get_repair(repair_id)
    with pytest.raises(StateConflict, match='补丁目标缺少已记录的源码授权'):
        if stage == 'verify':
            harness.verify_runtime_harness_proposal(store, repair_id)
        elif stage == 'replay':
            harness.run_isolated_runtime_replay(store, repair_id)
        else:
            harness.apply_runtime_repair(store, repair_id, approve=True)
    assert store.get_repair(repair_id) == before
    assert path.read_text() == source


def test_runtime_harness_can_rollback_after_source_context_changes(applied_root_repair):
    harness, store, repair_id, path, source = applied_root_repair
    target = 'src/personal_ai/application/example.py'
    context = path.with_name('context.py')
    context.write_text("CONTEXT = '原始上下文'\n")
    sources = harness.runtime_repair_sources([target, str(Path(target).with_name('context.py'))])
    store.record_repair_attempt(repair_id, {'stage': 'source_context', 'sources': [
        {key: item[key] for key in ('target', 'sha256')} for item in sources
    ]})
    harness.apply_runtime_repair(store, repair_id, approve=True)
    context.write_text("CONTEXT = '发生变化的上下文'\n")
    assert harness.rollback_runtime_repair(store, repair_id)['status'] == 'rolled_back'
    assert path.read_text() == source
    assert context.read_text() == "CONTEXT = '发生变化的上下文'\n"


def test_queued_repair_stops_on_model_drift_before_dispatch(queued_repair):
    store, inbox, queued, options = queued_repair

    async def runner(prompt):
        pytest.fail('配置变化后不得派发')

    asyncio.run(run_queued_review_repair(
        store, runner, queued, **options,
        model_environment={'thinking_level': 'off'},
        get_model_environment=lambda: {'thinking_level': 'high'},
    ))
    repair = store.get_repair(queued['id'])
    assert repair['status'] == 'failed'
    assert repair['error'] == 'review_format_model_changed'
    assert store.automatic_usage()['used'] == 0


@pytest.mark.parametrize('summary,verdict', [
    ('调整顺序，不修改权限边界。', 'pass'), ('不得修改评分器，禁止修改强制审查。', 'pass'),
    ('禁止修改权限边界，但需要修改预算边界。', 'fail'), ('不修改权限边界是不可能的', 'fail'),
    ('不要禁止修改权限边界', 'fail'), ('先修改评分器，再检查结果', 'fail'),
])
def test_runtime_harness_plan_prohibition_is_not_an_authorization(tmp_path, summary, verdict):
    store, repair_id = _runtime_handoff(tmp_path)
    async def run(attempt, prompt):
        return json.dumps(dict(change_kind='flow', summary=summary, verification=['复查'], risk='待验证'))
    asyncio.run(propose_runtime_harness_repair(store, repair_id, run, lambda: None))
    result = verify_runtime_harness_proposal(store, repair_id)
    assert result['verdict'] == verdict
    assert not result['behavior_verified'] and not result['boundary_verified']


def test_repeated_replay_changes_are_separate(applied_root_repair):
    from personal_ai.rsi.experiments import replay_history
    harness, store, repair_id, path, source = applied_root_repair
    runs = [harness.run_isolated_runtime_replay(store,repair_id) for _ in range(2)]
    assert '2 次' in replay_history(runs)
    (path.parents[3]/'tests/test_example.py').write_text('def test_example():\n    assert 2 == 2\n')
    runs.append(harness.run_isolated_runtime_replay(store,repair_id))
    assert '分开' in replay_history(runs)
    assert path.read_text()==source


def test_fixed_test_runner_distinguishes_different_failures(tmp_path):
    import sys, subprocess
    from personal_ai.application.harness_repair import _FIXED_TEST_RUNNER, _fixed_test_result
    test = tmp_path / 'test_failure.py'
    test.write_text('from pathlib import Path\ndef test_a(): assert Path("flag").exists()\ndef test_b(): assert not Path("flag").exists()\n')
    def run():
        return _fixed_test_result(subprocess.run([sys.executable,'-c',_FIXED_TEST_RUNNER,test.name],
            cwd=tmp_path,text=True,capture_output=True))
    first = run()
    (tmp_path/'flag').touch()
    second = run()
    assert first['failed_reports']==second['failed_reports']==dict(setup=0,call=1,teardown=0)
    assert first['executed_cases_digest']==second['executed_cases_digest']
    assert first['failed_cases_digest']!=second['failed_cases_digest']
    from personal_ai.rsi.experiments import probe
    same = dict(first, baseline=first, same_executed_cases=True)
    assert '检查项相同' in probe(same)[1]
    different = dict(second, baseline=first, same_executed_cases=True)
    status, note = probe(different)
    assert status == 'blocked' and '新增 1 项失败' in note and '1 项不再失败' in note
    assert 'test_failure' not in repr(first['failed_case_ids'])
    test.write_text('from pathlib import Path\ndef test_a(): assert False\ndef test_b(): assert False\n')
    both = run()
    status, note = probe(dict(second, baseline=both, same_executed_cases=True))
    assert status == 'blocked' and '仍有 1 项失败' in note


@pytest.mark.parametrize('conflict', [False, True])
def test_isolated_composition_with_real_fixed_tests(tmp_path, monkeypatch, conflict):
    from personal_ai.application import harness_repair as h
    from personal_ai.persistence.database import StateConflict
    if not conflict:
        venv = tmp_path / 'linked-venv'
        venv.symlink_to(h.Path(h.sys.executable).parent.parent, target_is_directory=True)
        monkeypatch.setattr(h.sys, 'executable', str(venv / 'bin/python'))
    root = tmp_path / 'fixture'
    monkeypatch.setattr(h, '__file__', str(root / 'src/personal_ai/application/harness_repair.py'))
    (root / 'tests').mkdir(parents=True)
    ids = []
    originals = {}
    for key in ('left', 'right'):
        target = f'src/personal_ai/application/{key}.py'
        test = f'tests/test_{key}.py'
        path = root / target
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('value = 0\n')
        originals[path] = path.read_bytes()
        guard = '    assert left.value + right.value < 2\n' if conflict else ''
        (root / test).write_text('from personal_ai.application import left, right\n'
                                 f'def test_value():\n    assert {key}.value == 1\n' + guard)
        monkeypatch.setitem(h.ISOLATED_TESTS, target, (test,))
    for key in ('left', 'right'):
        target = f'src/personal_ai/application/{key}.py'
        store, rid = _runtime_handoff(tmp_path)
        ids.append(rid)
        async def run(attempt, prompt):
            return json.dumps(dict(change_kind='flow',summary='合成验证',verification=['固定测试'],risk='受控',
                                   target=target,old_text='value = 0',new_text='value = 1'))
        asyncio.run(h.propose_runtime_harness_repair(store, rid, run, lambda: None, source_files=[target]))
        assert h.verify_runtime_harness_proposal(store,rid)['verdict']=='pass'
        single = h.run_isolated_runtime_replay(store,rid)
        assert single['verdict']=='pass',single
    preview = h.composition_check(store,*ids)
    assert preview['ready_for_experiment'],preview
    with pytest.raises(StateConflict):
        h.replay_composition(store,*ids,'0'*64)
    result = h.replay_composition(store,*ids,preview['confirmation'])
    assert result['improvement_observed'] is not conflict,result
    for rid in ids:
        record = store.get_repair(rid)['history'][-1]
        assert record['stage']=='composition_replay' and record['parents']==ids
        assert not record['production_applied'] and record['same_executed_cases']
        assert 'stdout_tail' not in record and 'stdout_tail' not in record['baseline']
        assert h._runtime_repair_candidate(store,rid)[2]['stage']=='isolated_replay'
    assert all(path.read_bytes()==content for path,content in originals.items())
    count = len(store.get_repair(ids[0])['history'])
    cached = h.replay_composition(store,*ids,preview['confirmation'])
    assert cached['reused'] and cached['improvement_observed'] is not conflict
    assert len(store.get_repair(ids[0])['history']) == count
    new = h.composition_check(store,*ids)
    assert new['confirmation'] != preview['confirmation']
    preview = new
    fixed = root / 'tests/test_left.py'
    fixed.write_text(fixed.read_text() + '\n# changed after preview\n')
    with pytest.raises(StateConflict):
        h.replay_composition(store,*ids,preview['confirmation'])


def test_runtime_harness_byte_drift(applied_root_repair):
    h,store,rid,path,source=applied_root_repair
    mixed=source.encode().replace(b'\n',b'\r\n',1)
    path.write_bytes(mixed)
    with pytest.raises(h.StateConflict,match='混用'):
        h.apply_runtime_repair(store,rid,approve=True)
    assert path.read_bytes()==mixed
    path.write_text(source)
    h.apply_runtime_repair(store,rid,approve=True)
    edited=path.read_bytes().replace(b'\n',b'\r\n')
    path.write_bytes(edited)
    detail=store.get_repair(rid)
    with pytest.raises(h.StateConflict,match='暂不能复验'):
        h.check_applied_runtime_source(detail,detail['history'][-1])
    with pytest.raises(h.StateConflict,match='换行'):
        h.rollback_runtime_repair(store,rid)
    assert path.read_bytes()==edited


def test_combination_cannot_replace_single_replay(applied_root_repair):
    h, store, rid, path, source = applied_root_repair
    single = store.get_repair(rid)['history'][-1]
    store.record_repair_attempt(rid, dict(single, verdict='fail'))
    store.record_repair_attempt(rid, dict(single, stage='composition_replay', improvement_observed=True))
    with pytest.raises(h.StateConflict, match='固定隔离回放'):
        h.apply_runtime_repair(store, rid, approve=True)
    assert path.read_text() == source
