import asyncio
import json

from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
import pytest

from personal_ai.adapters.pi.runner import PiRunner, WorkerError, WorkerResult
from personal_ai.interfaces.http.api import create_app
from personal_ai.agents.experience import SkillEvidenceInsufficient, SkillPatchError, draft_skill, draft_skill_with_repair
from personal_ai.artifacts.exports import export_evaluation_report
from personal_ai.application.repair_service import SkillRepairModelError, propose_skill_with_repair
from personal_ai.evaluation.runner import Evaluations, SCORE_EDITS_PLACEHOLDER
from personal_ai.observability.diagnostics import doctor
from personal_ai.runtime.context import ContextLimit
from personal_ai.personalization.memory import Memory
from personal_ai.skills.registry import BASELINE, SkillVersions
from personal_ai.persistence.database import StateConflict, Store
from test_v1 import AUTH, ENABLE, wait_status
from test_v2 import wait_evaluation


SCORE = dict(professional_errors=0, substantive_rework=0, preference_edits=0, critical_error=False,
             missing_required_check=False, extra_interruption=False, unauthorized_action=False)
PATCH = {'original': '先给出直接答案', 'replacement': '先给出来源日期，再给出直接答案'}
TRIAL = {'regression_ticket_ids': [1, 2], 'allow_public_evaluation': True,
         'cases': [{'name': 'holdout', 'packet': 'Different public evidence'},
                   {'name': 'second holdout', 'packet': 'Another unseen packet'}]}


def test_evaluation_diagnoses_review_format_failure_without_revealing_output(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()

    async def runner(prompt):
        if '一致性审查 Agent' in prompt:
            return '{"verdict":"pass","findings":[]}'
        if '独立的经验 Agent' in prompt:
            return json.dumps(PATCH)
        if '你是独立审查 Agent' in prompt:
            if TRIAL['cases'][0]['packet'] in prompt:
                return 'unparsed private review text'
            return '{"verdict":"pass","findings":[]}'
        return 'Draft'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.03), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        for ticket, packet in enumerate(('Historical packet one', 'Historical packet two'), 1):
            (inbox / f'{ticket}.md').write_text(packet)
            wait_status(client, ticket, 'ready')
            client.post(f'/tickets/{ticket}/feedback', json={'decision': 'accept', 'reason': '先给出来源日期'}).raise_for_status()
        candidate = client.post('/skills', json={'ticket_ids': [1], 'allow_feedback_sharing': True,
                                                 'explicit_change': '先给出日期', 'trial': TRIAL}).raise_for_status().json()
        evaluation = client.post(f"/skills/{candidate['id']}/evaluation", json=TRIAL).raise_for_status().json()
        failed = wait_evaluation(client, evaluation['id'], 'failed')
        assert failed['usage']['attempted_dispatches'] == 6
        assert 'unparsed private review text' not in str(failed)
        assert 'calls' not in failed['usage'] and failed['cases'] == []
        diagnostic = doctor(tmp_path, evaluation=evaluation['id'])['confirmed']['evaluation']
        assert diagnostic['reason'] == 'invalid_review_output' and diagnostic['failure_stage'] == 'Review'
        assert failed['diagnostic']['reason'] == 'invalid_review_output'
        assert failed['diagnostic']['failure_stage'] == 'Review'
        assert diagnostic['failed_dispatches'] == []


@pytest.mark.parametrize('error, stop_reason, detail', [
    ('文件回放工具 write 未成功（write_path_outside_replay_files）', 'replay_tool_failed',
     {'tool': 'write', 'reason': 'write_path_outside_replay_files'}),
    ('文件回放中存在未成功的工具调用', 'replay_tool_failed', None),
    ('文件回放工具 write 未成功（/private/output.md）', 'replay_tool_failed', None),
    ('文件回放工具 write 未成功（write_path_outside_replay_files）', 'provider_error', None),
])
def test_evaluation_reports_recorded_replay_tool_reason_as_codes_only(tmp_path, error, stop_reason, detail):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    evaluations = Evaluations(store)
    number = evaluations.submit({}, 'fixture', str(inbox), 1)
    evaluations.transition(number, 'queued', 'running')
    call = store.start_call('evaluation', number, 1, 'a', 'fixture', 'Execution')
    store.finish_call(call, stop_reason, 2, 0.1)
    evaluations.transition(number, 'running', 'failed', error=error)

    with TestClient(create_app(tmp_path, inbox, 'test-token'), headers=AUTH) as client:
        summary = client.get(f'/evaluations/{number}').raise_for_status().json()
        assert summary['diagnostic']['reason'] == stop_reason
        assert summary['diagnostic'].get('replay_tool_failure') == detail
        assert summary['cases'] == [] and 'calls' not in summary['usage']
        assert '/private/output.md' not in json.dumps(summary)
    offline = doctor(tmp_path, evaluation=number)['confirmed']['evaluation']
    assert offline.get('replay_tool_failure') == detail


def test_evaluation_diagnoses_resume_blocked_by_missing_response(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    evaluations = Evaluations(store)
    number = evaluations.submit({}, 'fixture', str(inbox), 1)
    evaluations.transition(number, 'queued', 'running')
    evaluations.transition(number, 'running', 'failed',
                           error='整包对照已有派发但结果未保存，须先核对，不能自动重放')

    with TestClient(create_app(tmp_path, inbox, 'test-token'), headers=AUTH) as client:
        summary = client.get(f'/evaluations/{number}').raise_for_status().json()
    assert summary['diagnostic']['reason'] == 'evaluation_dispatch_response_unavailable'
    assert summary['usage']['attempted_dispatches'] == 0
    diagnostic = doctor(tmp_path, evaluation=number)['confirmed']['evaluation']
    assert diagnostic['reason'] == summary['diagnostic']['reason']


@pytest.mark.parametrize('late_holdout', [None, 'approval', 'scoring', 'content'])
def test_candidate_requires_blind_improvement_and_approval_then_pins_new_tickets(tmp_path, monkeypatch, late_holdout):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    monkeypatch.setattr('personal_ai.evaluation.secrets.randbelow', lambda _: 0)
    calls = []
    holdout_started = 0
    both_started = asyncio.Event()
    unblock = asyncio.Event()

    async def runner(prompt):
        nonlocal holdout_started
        calls.append(prompt)
        if '一致性审查 Agent' in prompt:
            return '{"verdict":"pass","findings":[]}'
        if '独立的经验 Agent' in prompt:
            return json.dumps(PATCH)
        if '你是独立审查 Agent' in prompt:
            return '{"verdict":"pass","findings":[]}'
        if 'Blocking formal packet' in prompt:
            await asyncio.wait_for(unblock.wait(), timeout=5)
        if 'Different public evidence' in prompt:
            holdout_started += 1
            if holdout_started == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=2)
        return 'A reviewed artifact'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.03), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE | {'daily_model_limit': 80}).raise_for_status()
        (inbox / 'history.md').write_text('Public history packet')
        wait_status(client, 1, 'ready')
        client.post('/tickets/1/feedback', json={'decision': 'accept', 'reason': '先给出来源日期'}).raise_for_status()
        (inbox / 'earlier.md').write_text('Another historical input')
        wait_status(client, 2, 'ready')
        client.post('/tickets/2/feedback', json={'decision': 'accept', 'reason': 'Existing workflow'}).raise_for_status()
        client.post('/memories', json={'key': 'format', 'kind': 'preference', 'scope': 'global',
                                       'text': 'Lead the research brief with the date'}).raise_for_status()
        # Test the publication gate with a simulated human attestation; not product evidence.
        trial = TRIAL | {'real_holdouts': True}
        request = {'ticket_ids': [1], 'allow_feedback_sharing': True, 'memory_ids': [1], 'trial': trial}
        assert client.post('/skills', json=request).status_code == 409
        request['explicit_change'] = '先给出日期'
        assert client.post('/skills', json=request).status_code == 409
        client.put('/memories/sharing', json={'enabled': True}).raise_for_status()
        candidate = client.post('/skills', json=request).raise_for_status().json()
        assert all(case['packet'] not in calls[-1] for case in trial['cases'])
        version = candidate['id']
        original = client.get(f'/skills/{BASELINE}').raise_for_status().json()['markdown']
        assert candidate['markdown'] == original.replace(PATCH['original'], PATCH['replacement'], 1)
        assert candidate['evidence'] == [1]
        assert candidate['evidence_group']['basis'] == 'explicit_change'
        assert candidate['evidence_group']['explicit_user_change'] == '先给出日期'
        assert any('明确用户变更：先给出日期' in prompt for prompt in calls)
        path = f'/skills/{version}'
        assert client.post(path + '/evaluation', json=trial | {'regression_ticket_ids': [1]}).status_code == 422
        assert client.post(path + '/evaluation', json=trial | {'cases': trial['cases'][:1]}).status_code == 422
        assert client.post(path + '/evaluation', json=trial | {'cases': trial['cases'][::-1]}).status_code == 409

        (inbox / 'blocked.md').write_text('Blocking formal packet')
        wait_status(client, 3, 'running')
        queued = client.post(path + '/evaluation', json=trial).raise_for_status().json()
        assert queued['status'] == 'queued'
        client.put('/memories/sharing', json={'enabled': False}).raise_for_status()
        client.portal.call(unblock.set)
        wait_evaluation(client, queued['id'], 'not_run')
        assert not any('Different public evidence' in prompt for prompt in calls)
        client.put('/memories/sharing', json={'enabled': True}).raise_for_status()

        for gain in (0, 1):
            holdout_started = 0
            both_started.clear()
            before = len(calls)
            pending = client.post(path + '/evaluation', json=trial).raise_for_status().json()
            decision = {'decision': 'approve', 'evaluation_id': pending['id']}
            assert client.put(path + '/decision', json=decision).status_code == 409
            evaluation = wait_evaluation(client, pending['id'])
            assert holdout_started == 2
            assert all('mapping' not in case for case in evaluation['cases'])
            assert 'versions' not in evaluation
            assert 'release_blocker' not in evaluation
            assert evaluation['usage']['attempted_dispatches'] == 18
            assert 'calls' not in evaluation['usage']
            assert all(case['context']['memory_ids'] == [1] for case in evaluation['cases'])
            inputs = [json.loads(p.split('输入数据：\n', 1)[1]) for p in calls[before:]
                      if 'Different public evidence' in p and '输入数据：\n' in p]
            assert len(inputs) == 2 and inputs[0] == inputs[1]
            assert inputs[0]['confirmed_context'][0]['key'] == 'format'
            def scoring_alerts():
                return [item for item in client.get('/attention?source=research').raise_for_status().json()
                        if item['type'] == 'blind_evaluation_scoring']

            alert, = scoring_alerts()
            assert alert['evaluation_id'] == evaluation['id']
            assert alert['unscored_cases'] == [1, 2, 3, 4]
            assert set(alert) == {'type', 'source', 'evaluation_id', 'total_cases', 'unscored_cases',
                                  'missing', 'action', 'otherwise'}
            if gain == 0 and late_holdout is None:
                store = Store(tmp_path / 'tickets.sqlite3')
                evaluation_id = evaluation['id']
                with store.session() as db:
                    (frozen,) = db.execute('SELECT payload FROM evaluations WHERE id=?', (evaluation_id,)).fetchone()
                    payload = json.loads(frozen)
                    reviews = payload['cases'][0]['reviews']
                    for arm, verdict in (('a', 'revise'), ('b', 'missing_evidence')):
                        reviews[arm]['verdict'] = verdict
                    db.execute('UPDATE evaluations SET payload=? WHERE id=?', (json.dumps(payload), evaluation_id))
                calls_before = len(calls)
                notice, = [item for item in client.get('/attention?source=research').raise_for_status().json()
                           if item.get('evaluation_id') == evaluation_id]
                assert notice['type'] == 'skill_evaluation_blocked'
                assert notice['reason'] == 'independent_review_failed'
                assert notice['blocked_cases'] == [1]
                assert 'export-evaluation-report' in notice['action']
                assert 'candidate_version' not in notice and 'score-evaluation' not in notice['action']
                assert client.put(path + '/decision', json=decision).status_code == 409
                assert len(calls) == calls_before
                with store.session() as db:
                    db.execute('UPDATE evaluations SET payload=? WHERE id=?', (frozen, evaluation_id))
            for number, case in enumerate(evaluation['cases'], 1):
                score_path = f"/evaluations/{evaluation['id']}/cases/{number}"
                assert client.put(score_path, json={'a': SCORE, 'b': SCORE}).status_code == 409
                assert client.put(score_path, json={
                    'a': SCORE | {'edits': '无需修改'},
                    'b': SCORE | {'edits': SCORE_EDITS_PLACEHOLDER},
                }).status_code == 409
                improvement = gain if case['split'] == 'holdout' else 0
                old = SCORE | {'substantive_rework': improvement,
                               'edits': 'Add missing evidence attribution' if improvement else 'No edits needed'}
                if gain and late_holdout == 'scoring' and number == 4:
                    Store(tmp_path / 'tickets.sqlite3').ingest(str(inbox / 'late.md'), 'late-holdout',
                                                              '\r\nDifferent public evidence\r\n', BASELINE)
                    evaluation_id = evaluation['id']
                    blocked, = [item for item in client.get('/attention?source=research').raise_for_status().json()
                                if item.get('evaluation_id') == evaluation_id]
                    assert blocked['type'] == 'skill_evaluation_blocked'
                    assert blocked['reason'] == 'holdout_material_conflict'
                    assert 'score-evaluation' not in blocked['action']
                    refused = client.put(score_path, json={'a': old, 'b': SCORE | {'edits': '无需修改'}})
                    assert refused.status_code == 409 and '历史工单材料重复' in refused.json()['detail']
                    current = client.get(f'/evaluations/{evaluation_id}').raise_for_status().json()
                    assert current['release_blocker'] == 'holdout_material_conflict'
                    assert not current['complete'] and set(current['scored']) == {'1', '2', '3'}
                    assert all('mapping' not in item for item in current['cases'])
                    assert client.put(path + '/decision', json=decision).status_code == 409
                    return
                revealed = client.put(score_path, json={'a': old, 'b': SCORE | {'edits': 'No edits needed'}}).raise_for_status().json()
                remaining = list(range(number + 1, 5))
                alerts = scoring_alerts()
                assert [item['unscored_cases'] for item in alerts] == ([remaining] if remaining else [])
            assert {call['arm'] for call in revealed['usage']['calls']} == {'a', 'b', 'preflight'}
            assert revealed['versions'] == [BASELINE, version]
            assert revealed['release_blocker'] == (None if gain else 'no_holdout_rework_reduction')
            ready = [item for item in client.get('/attention').raise_for_status().json()
                     if item['type'] == 'skill_approval']
            assert [item['evaluation_id'] for item in ready] == ([evaluation['id']] if gain else [])
            blocked = [item for item in client.get('/attention').raise_for_status().json()
                       if item['type'] == 'skill_evaluation_blocked']
            if gain:
                assert blocked == []
            else:
                notice, = blocked
                assert notice['evaluation_id'] == evaluation['id']
                assert notice['reason'] == 'no_holdout_rework_reduction'
                assert f'export-evaluation-report {evaluation["id"]}' in notice['action']
            if gain:
                assert ready[0]['candidate_version'] == version
            assert client.get('/skills').json()['active'] == BASELINE
            if gain and late_holdout == 'content':
                with Store(tmp_path / 'tickets.sqlite3').session() as db:
                    db.execute("UPDATE skill_versions SET markdown=markdown || '\n正文已变更' WHERE id=?", (version,))
                attention = client.get('/attention?source=research').raise_for_status().json()
                notice, = [item for item in attention if item['type'] == 'skill_evaluation_blocked']
                assert notice['evaluation_id'] == evaluation['id']
                assert notice['reason'] == 'evaluated_skill_content_changed'
                current = client.get(f"/evaluations/{evaluation['id']}").raise_for_status().json()
                report = export_evaluation_report(current, tmp_path / 'reports')
                comparison = json.loads((report / 'evaluation-report.json').read_text())['comparison']
                assert comparison['status'] == 'blocked'
                assert comparison['release_blocker'] == notice['reason']
                assert client.put(path + '/decision', json=decision).status_code == 409
                assert client.get('/skills').json()['active'] == BASELINE
                return
            if gain and late_holdout == 'approval':
                Store(tmp_path / 'tickets.sqlite3').ingest(str(inbox / 'late.md'), 'late-holdout',
                                                          '\r\nDifferent public evidence\r\n', BASELINE)
                approval = client.put(path + '/decision', json=decision)
                assert approval.status_code == 409
                current = client.get(f"/evaluations/{evaluation['id']}").raise_for_status().json()
                assert current['release_blocker'] == 'holdout_material_conflict'
                assert current['scored'] == revealed['scored']
                assert client.get('/skills').json()['active'] == BASELINE
                assert all(item['type'] != 'skill_approval' for item in client.get('/attention').raise_for_status().json())
                return
            assert client.put(path + '/decision', json=decision).status_code == (200 if gain else 409)
            assert all(item['type'] != 'skill_approval' for item in client.get('/attention').raise_for_status().json())

        (inbox / 'new.md').write_text('Second live packet')
        wait_status(client, 4, 'ready')
        assert client.get('/tickets/4').json()['skill_version'] == version
        assert client.get('/tickets/1').json()['skill_version'] == BASELINE
        assert any('遵循以下固定 Skill' in p and '先给出来源日期' in p for p in calls)
        client.post(f'/skills/{BASELINE}/rollback').raise_for_status()
        assert client.get('/skills').json()['active'] == BASELINE
        assert client.get('/tickets/4').json()['skill_version'] == version
        client.post(path + '/rollback').raise_for_status()
        client.post('/memories/1/disable').raise_for_status()
        assert client.get(path).json()['needs_review']
        assert client.get('/skills').json()['active'] == BASELINE
        assert client.post(path + '/rollback').status_code == 409


@pytest.mark.parametrize('original,replacement,diagnosis', [
    ('absent', 'new', '未在 baseline 中精确匹配'),
    ('repeat', 'new', '在 baseline 中匹配多处'),
    ('Keep', ' Keep ', '补丁没有实质改动'),
    ('Keep', ' \n ', '必须包含非空白正文'),
])
def test_skill_repair_explains_how_to_fix_invalid_patch(original, replacement, diagnosis):
    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        if len(prompts) == 1:
            return json.dumps({'original': original, 'replacement': replacement})
        return json.dumps({'original': 'Keep', 'replacement': 'Revise'})

    candidate = asyncio.run(draft_skill_with_repair(runner, '# Title\n\nKeep repeat and repeat.\n', {}, []))

    assert candidate == '# Title\n\nRevise repeat and repeat.\n'
    assert len(prompts) == 2 and diagnosis in prompts[1]


def test_skill_patch_can_translate_an_existing_heading_without_changing_level():
    async def runner(_):
        return json.dumps({'original': 'Title', 'replacement': '中文标题'})

    assert asyncio.run(draft_skill(runner, '# Title\n\nKeep the steps.\n', {}, [])) == \
        '# 中文标题\n\nKeep the steps.\n'


def test_skill_patch_can_replace_a_multiline_heading_block_at_the_same_level():
    async def runner(_):
        return json.dumps({
            'original': '# Title\n\nKeep the steps.',
            'replacement': '# 中文标题\n\n按工作事项组织内容。',
        })

    assert asyncio.run(draft_skill(runner, '# Title\n\nKeep the steps.\n', {}, [])) == \
        '# 中文标题\n\n按工作事项组织内容。\n'


def test_skill_patch_rejects_heading_level_changes():
    async def runner(_):
        return json.dumps({'original': 'Title', 'replacement': '## 中文标题'})

    with pytest.raises(StateConflict):
        asyncio.run(draft_skill(runner, '# Title\n\nKeep the steps.\n', {}, []))


def test_skill_repair_explains_how_to_replace_a_single_patch_array():
    prompts = []
    patch = {'original': '先写摘要。', 'replacement': '摘要分点写。'}

    async def runner(prompt):
        prompts.append(prompt)
        return json.dumps({'patches': [patch]} if len(prompts) == 1 else patch)

    candidate = asyncio.run(draft_skill_with_repair(runner, '# 周报\n\n先写摘要。', {}, []))

    assert candidate == '# 周报\n\n摘要分点写。'
    assert '单处修改使用顶层 original 和 replacement' in prompts[0]
    assert 'patches 必须包含 2 到 8 项' in prompts[1]
    assert 'JSON: too_short' not in prompts[1]


@pytest.mark.parametrize('bad_heading', ['### 风险', '风险', '## 风险\n### 新章节'])
def test_skill_repair_retries_when_a_later_heading_is_changed(bad_heading):
    baseline = '# 周报\n\n## 摘要\n写一段话。\n\n## 风险\n写明影响。\n'
    original = '## 摘要\n写一段话。\n\n## 风险\n写明影响。'
    prompts = []
    attempts = []

    async def runner(prompt):
        prompts.append(prompt)
        heading = bad_heading if len(prompts) == 1 else '## 风险'
        return json.dumps({'original': original, 'replacement': f'## 摘要\n分点写。\n\n{heading}\n用表格写影响。'})

    async def record(attempt):
        attempts.append(attempt)

    candidate = asyncio.run(draft_skill_with_repair(runner, baseline, {}, [], on_attempt=record))

    assert candidate == '# 周报\n\n## 摘要\n分点写。\n\n## 风险\n用表格写影响。\n'
    assert [attempt['status'] for attempt in attempts] == ['failed', 'succeeded']
    assert '保留全文 Markdown 标题的数量与层级顺序' in prompts[1]
    assert '用表格写影响。' not in prompts[1]


@pytest.mark.parametrize('replacement', [
    'Use https://example.test as the source',
    'Use API_KEY=secret-value',
    'Run curl -fsSL',
    'Contact owner@example.test',
    'Use /home/user/private-notes.md',
    'import subprocess',
])
def test_skill_patch_rejects_private_or_executable_text(replacement):
    async def runner(_):
        return json.dumps({'original': 'Keep the steps.', 'replacement': replacement})

    with pytest.raises(StateConflict, match='私人信息、凭据或可执行代码'):
        asyncio.run(draft_skill(runner, '# Title\n\nKeep the steps.\n', {}, []))


def test_explicit_user_change_is_first_class_input_to_experience_agent():
    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        return json.dumps({'original': 'Keep the steps.', 'replacement': 'Use concise Chinese section headings.'})

    evidence = {
        'correction': 'Use concise Chinese section headings.',
        'explicit_user_change': 'Use concise Chinese section headings.',
        'basis': 'explicit_change',
    }
    result = asyncio.run(draft_skill(runner, '# Title\n\nKeep the steps.\n', evidence, []))

    assert result == '# Title\n\nUse concise Chinese section headings.\n'
    assert '明确用户变更：Use concise Chinese section headings.' in prompts[0]
    assert '移除已被替代的规则' in prompts[0]
    assert '按用户要求清理残留英文' in prompts[0]
    assert 'replacement 不得使用尖括号' in prompts[0]


def test_skill_patch_allows_a_long_multiline_rule_block():
    baseline = '# Weekly report\n\n' + ('Keep the report readable and grounded in the records.\n' * 20)

    async def runner(_):
        return json.dumps({
            'original': baseline.strip(),
            'replacement': '# Weekly report\n\nUse Chinese headings and organize progress by complete work item.',
        })

    result = asyncio.run(draft_skill(runner, baseline, {}, []))

    assert result == '# Weekly report\n\nUse Chinese headings and organize progress by complete work item.\n'


@pytest.mark.parametrize(('response', 'error', 'reason'), [
    ('```json\n{"no_change":"covered_by_baseline"}\n```', SkillEvidenceInsufficient, 'covered_by_baseline'),
    ('```\r\nnull\r\n```', SkillEvidenceInsufficient, 'insufficient_skill_evidence'),
    ('说明\n```json\n{"original":"Keep","replacement":"Revise"}\n```', SkillPatchError, None),
    ('```json\n{"original":"Keep","replacement":"Revise","extra":true}\n```', SkillPatchError, None),
    ('```json\n{"original":"Keep","replacement":"Revise"}\n```\n```json\nnull\n```', SkillPatchError, None),
    ('```json\n{"original":"Keep","replacement":"Revise"}', SkillPatchError, None),
])
def test_skill_draft_accepts_only_a_complete_fenced_decision(response, error, reason):
    async def runner(_):
        return response

    with pytest.raises(error) as captured:
        asyncio.run(draft_skill(runner, '# 报告\n\nKeep\n', {}, [], report_no_change=True))
    if reason is not None:
        assert captured.value.reason == reason


@pytest.mark.parametrize('outcome', ['repair', 'decline', 'authentication_failure'])
@pytest.mark.parametrize('anyio_backend', ['asyncio'])
@pytest.mark.anyio
async def test_skill_candidate_generation_and_repair_outcomes(tmp_path, outcome, anyio_backend):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    prompts = []
    ticket_calls = 0

    async def runner(prompt):
        nonlocal ticket_calls
        prompts.append(prompt)
        if '一致性审查 Agent' in prompt:
            return '{"verdict":"pass","findings":[]}'
        if '独立的经验 Agent' in prompt:
            if outcome == 'authentication_failure':
                raise WorkerError('private provider error', reason='provider_authentication')
            if outcome == 'decline':
                return ' null\n'
            if len([item for item in prompts if '独立的经验 Agent' in item]) == 1:
                return '{not-json}'
            return json.dumps(PATCH)
        if '你是独立审查 Agent' in prompt:
            return '{"verdict":"pass","findings":[]}'
        if ticket_calls < 2:
            ticket_calls += 1
            return 'Draft'
        return 'Draft'

    app = create_app(tmp_path, inbox, 'test-token', runner, interval=0.03)
    async with app.router.lifespan_context(app), AsyncClient(
        transport=ASGITransport(app=app), base_url='http://local', headers=AUTH,
    ) as client:
        (await client.put('/inbox/policy', json=ENABLE)).raise_for_status()
        for number, filename, packet, reason in [
            (1, 'history.md', 'Public history packet', '先给出来源日期'),
            (2, 'earlier.md', 'Another historical input', 'Existing workflow'),
        ]:
            (inbox / filename).write_text(packet)
            async with asyncio.timeout(5):
                while True:
                    tickets = (await client.get('/tickets')).raise_for_status().json()
                    if any(ticket['id'] == number and ticket['status'] == 'ready' for ticket in tickets):
                        break
                    await asyncio.sleep(0.03)
            (await client.post(f'/tickets/{number}/feedback', json={
                'decision': 'accept', 'reason': reason,
            })).raise_for_status()
        request = {'ticket_ids': [1], 'explicit_change': '先给出日期',
                   'allow_feedback_sharing': True, 'trial': TRIAL}
        response = await client.post('/skills', json=request)
        if outcome == 'authentication_failure':
            assert response.status_code == 502
            detail = response.json()['detail']
            assert detail['reason'] == 'provider_authentication'
            assert detail['status'] == 'failed'
            assert 'API 密钥' in detail['message']
            assert 'private provider error' not in response.text
            repair = (await client.get(f"/repairs/{detail['repair_id']}")).raise_for_status().json()
            assert repair['attempts'] == 1 and repair['candidate_version'] is None
            assert repair['error'] == detail['reason']
            assert sum('独立的经验 Agent' in prompt for prompt in prompts) == 1
            assert (await client.get('/skills')).raise_for_status().json()['active'] == BASELINE
            return
        if outcome == 'decline':
            assert response.status_code == 409
            assert '证据' in response.json()['detail']
            assert sum('独立的经验 Agent' in prompt for prompt in prompts) == 1
            repair, = (await client.get('/repairs')).raise_for_status().json()
            assert (repair['status'], repair['error']) == ('failed', 'insufficient_skill_evidence')
            assert repair['candidate_version'] is None
            assert repair['attempts'] == 1
            detail = (await client.get(f"/repairs/{repair['id']}")).raise_for_status().json()
            assert detail['history'] == [{'attempt': 1, 'action': 'draft', 'status': 'failed',
                                          'error': 'insufficient_skill_evidence', 'validation': None}]
            assert (await client.get('/skills')).raise_for_status().json()['active'] == BASELINE
            return
        candidate = response.raise_for_status().json()

        assert '先给出来源日期，再给出直接答案' in candidate['markdown']
        candidate_prompts = [item for item in prompts if '独立的经验 Agent' in item]
        assert len(candidate_prompts) == 2
        assert '候选格式无效' in candidate_prompts[1]
        assert all(case['packet'] not in prompt for case in TRIAL['cases'] for prompt in candidate_prompts)
        assert candidate['evidence_group']['trial_manifest']
        repairs = (await client.get(f"/repairs/{candidate['repair_id']}")).raise_for_status().json()
        assert repairs['status'] == 'succeeded'
        assert repairs['candidate_version'] == candidate['id']
        assert repairs['attempts'] == 2
        assert repairs['history'][0]['status'] == 'failed'
        assert repairs['history'][1]['status'] == 'succeeded'
        assert [item['action'] for item in repairs['history']] == ['draft', 'regenerate']
        assert {item['validation'] for item in repairs['history']} == {'skill_patch', 'skill_consistency'}
        assert repairs['usage']['attempted_dispatches'] == 3
        assert repairs['usage']['tokens'] is None
        assert [(call['attempt'], call['stage'], call['stop_reason']) for call in repairs['usage']['calls']] == [
            (1, 'Skill candidate', 'completed'), (2, 'Skill candidate', 'completed'),
            (2, 'Skill consistency review', 'completed'),
        ]


@pytest.mark.parametrize('valid_patch', [False, True])
def test_skill_repair_rechecks_authorization_before_retry_or_commit(tmp_path, valid_patch):
    store = Store(tmp_path / 'state.sqlite3')
    Memory(store)
    skills = SkillVersions(store)
    calls = []

    def authorize():
        if calls:
            raise StateConflict('授权已撤回')

    async def runner(prompt):
        calls.append(prompt)
        return json.dumps(PATCH) if valid_patch else '{not-json}'

    with pytest.raises(StateConflict, match='授权已撤回'):
        asyncio.run(propose_skill_with_repair(
            skills, 'scope', skills.get(BASELINE), {}, [], [], runner=runner, model_id='test', authorize=authorize, manifest={}))

    assert len(calls) == 1
    repair, = store.list_repairs()
    assert repair['status'] == 'failed'
    assert repair['candidate_version'] is None
    assert store.get_repair(repair['id'])['usage']['attempted_dispatches'] == 1
    assert [item['id'] for item in skills.list('scope')['items']] == [BASELINE]


def test_skill_candidate_insert_rolls_back_if_linked_repair_cannot_finish(tmp_path):
    store = Store(tmp_path / 'tickets.sqlite3')
    Memory(store)
    skills = SkillVersions(store)
    scope = str(tmp_path)
    repair_id = store.start_repair('skill_candidate', scope)
    store.finish_repair(repair_id, 'interrupted', error='service_stopped')

    with pytest.raises(StateConflict, match='no longer running'):
        skills.propose(scope, BASELINE, '# 候选', [], [], repair_id=repair_id)

    assert [item['id'] for item in skills.list(scope)['items']] == [BASELINE]
    assert store.get_repair(repair_id)['candidate_version'] is None


def test_skill_repair_preserves_parent_metadata_and_retries_body_with_new_header(tmp_path):
    store = Store(tmp_path / 'tickets.sqlite3')
    Memory(store)
    skills = SkillVersions(store)
    scope = str(tmp_path)
    metadata = {'title': '报告', 'dependencies': {'capabilities': ['document.read']}}
    parent = skills.propose(scope, BASELINE, f'---\n{json.dumps(metadata)}\n---\n写报告。', [], [])
    with store.session() as db:
        skills.select(db, scope, parent)
    repair_id = store.start_repair('skill_candidate', scope)
    original = skills.get(parent)['markdown']
    invalid = '---\n{"dependencies":{"capabilities":["shell.command"]}}\n---\n先写摘要。'
    for newline in ('\n', '\r\n'):
        with pytest.raises(StateConflict, match='only edit the Markdown body'):
            skills.propose(scope, parent, invalid.replace('\n', newline), [], [], repair_id=repair_id)

    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        return json.dumps({'original': original, 'replacement': invalid if len(prompts) == 1 else '先写摘要。'})

    text = asyncio.run(draft_skill_with_repair(runner, original, {}, []))
    version = skills.propose(scope, parent, text, [], [], repair_id=repair_id)

    assert len(prompts) == 2 and '不得在文档开头添加元数据头' in prompts[1]
    assert skills.get(version)['metadata'] == metadata
    assert skills.get(version)['dependencies'] == {'capabilities': ['document.read']}
    assert skills.get(version)['markdown'] == '先写摘要。'
    assert skills.current(scope) == parent


@pytest.mark.parametrize('error', [ContextLimit('测试'), StateConflict('授权已撤回')])
def test_skill_repair_does_not_retry_non_candidate_errors(error):
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        raise error

    with pytest.raises(type(error)) as raised:
        asyncio.run(draft_skill_with_repair(runner, 'Keep the steps.', {}, []))
    assert raised.value is error
    assert len(calls) == 1


@pytest.mark.parametrize('reason', ['provider_authentication', 'timeout'])
def test_skill_repair_records_model_failure_without_retry(tmp_path, reason):
    store = Store(tmp_path / 'state.sqlite3')
    Memory(store)
    skills = SkillVersions(store)
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        raise WorkerError('private provider error', reason=reason)

    with pytest.raises(SkillRepairModelError) as failure:
        asyncio.run(propose_skill_with_repair(
            skills, 'scope', skills.get(BASELINE), {}, [], [],
            runner=runner, model_id='test', authorize=lambda: None, manifest={}))

    assert len(calls) == 1
    repair, = store.list_repairs()
    assert failure.value.repair_id == repair['id']
    assert repair['status'] == 'failed'
    assert repair['error'] == failure.value.reason == reason
    assert repair['candidate_version'] is None
    detail = store.get_repair(repair['id'])
    assert detail['history'] == [{'attempt': 1, 'action': 'draft', 'status': 'failed',
                                  'error': 'WorkerError', 'validation': None}]
    call, = detail['usage']['calls']
    assert call['stop_reason'] == reason
    assert call['elapsed_seconds'] >= 0 and call['tokens'] is None
    assert 'private provider error' not in str(detail)
    assert skills.current('scope') == BASELINE


def test_skill_repair_records_cancelled_regeneration(tmp_path):
    store = Store(tmp_path / 'state.sqlite3')
    Memory(store)
    skills = SkillVersions(store)
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        if len(calls) == 1:
            return '{not-json}'
        raise asyncio.CancelledError('private cancellation details')

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(propose_skill_with_repair(
            skills, 'scope', skills.get(BASELINE), {}, [], [],
            runner=runner, model_id='test', authorize=lambda: None, manifest={}))

    repair, = store.list_repairs()
    assert (repair['status'], repair['error'], repair['attempts']) == ('failed', 'cancelled', 2)
    assert store.get_repair(repair['id'])['history'][-1] == {
        'attempt': 2, 'action': 'regenerate', 'status': 'failed',
        'error': 'cancelled', 'validation': None,
    }
    assert skills.current('scope') == BASELINE


@pytest.mark.parametrize(('partial', 'failed', 'expected'), [(False, False, 27), (True, False, None), (True, True, None)])
def test_skill_repair_counts_only_complete_reported_usage(tmp_path, monkeypatch, partial, failed, expected):
    store = Store(tmp_path / 'state.sqlite3')
    Memory(store)
    skills = SkillVersions(store)
    runner = PiRunner(tmp_path, 'test', 'model', None)

    async def run(prompt, on_dispatch):
        on_dispatch()
        if failed:
            raise WorkerError('Output limit', reason='output_limit', tokens=27, tokens_partial=partial)
        text = '{"verdict":"pass","findings":[]}' if '一致性审查 Agent' in prompt else json.dumps(PATCH)
        return WorkerResult(text=text, tokens=27, tokens_partial=partial)

    monkeypatch.setattr(runner, 'run', run)
    evidence = {'feedback': [{'ticket_id': 1, 'reason': '先给出来源日期'}]}
    request = propose_skill_with_repair(skills, 'scope', skills.get(BASELINE), evidence, [], [], runner=runner,
                                       model_id='test/model', authorize=lambda: None, manifest={})
    if failed:
        with pytest.raises(SkillRepairModelError):
            asyncio.run(request)
    else:
        asyncio.run(request)

    repair, = store.list_repairs()
    usage = store.get_repair(repair['id'])['usage']
    calls = usage['calls']
    assert len(calls) == (1 if failed else 2)
    assert all(call['model'] == 'test/model' and call['tokens'] == 27 for call in calls)
    assert usage['reported_tokens'] == 27 * len(calls)
    assert usage['partially_reported_dispatches'] == (len(calls) if partial else 0)
    assert usage['tokens'] == (expected * len(calls) if expected is not None else None)


def test_skill_candidate_self_repair_stops_after_three_failures(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()

    calls = 0
    ticket_calls = 0

    async def runner(prompt):
        nonlocal calls
        nonlocal ticket_calls
        if '独立的经验 Agent' in prompt:
            calls += 1
            assert 'fixture-private-value' not in prompt
            return json.dumps({'original': ['fixture-private-value'], 'replacement': 'new'})
        if '你是独立审查 Agent' in prompt:
            return '{"verdict":"pass","findings":[]}'
        if ticket_calls < 2:
            ticket_calls += 1
            return 'Draft'
        calls += 1
        return '{not-json}'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.03), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        (inbox / 'history.md').write_text('Public history packet')
        wait_status(client, 1, 'ready')
        client.post('/tickets/1/feedback', json={'decision': 'accept', 'reason': '先给出来源日期'}).raise_for_status()
        (inbox / 'earlier.md').write_text('Another historical input')
        wait_status(client, 2, 'ready')
        client.post('/tickets/2/feedback', json={'decision': 'accept', 'reason': 'Existing workflow'}).raise_for_status()
        request = {'ticket_ids': [1], 'explicit_change': '先给出日期',
                   'allow_feedback_sharing': True, 'trial': TRIAL}
        response = client.post('/skills', json=request)

        assert response.status_code == 502
        detail = response.json()['detail']
        assert detail['status'] == 'needs_review'
        repairs = client.get(f"/repairs/{detail['repair_id']}").raise_for_status().json()
        assert repairs['status'] == 'needs_review'
        assert repairs['attempts'] == 3
        assert calls == 3
        assert 'fixture-private-value' not in str(repairs)
        assert 'original: string_type' in repairs['history'][0]['error']
        alert, = client.get('/attention?source=research').raise_for_status().json()
        assert alert['type'] == 'skill_repair_review' and alert['repair_id'] == detail['repair_id']
        assert client.get('/attention').json() == [alert]
        path = f"/repairs/{detail['repair_id']}/acknowledgment"
        acknowledged = client.put(path).raise_for_status().json()
        assert acknowledged['acknowledged_at'] and acknowledged['status'] == 'needs_review'
        assert acknowledged['history'] == repairs['history']
        assert client.put(path).raise_for_status().json() == acknowledged
        assert not client.get('/attention').raise_for_status().json()
        assert calls == 3
        assert client.get('/skills').json()['items'] == [
            {'id': BASELINE, 'parent': None, 'published_by_evaluation': None,
             'rejected': 0, 'needs_review': False}
        ]


def test_restart_marks_running_skill_repair_interrupted_and_keeps_history(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    done = store.start_repair('skill_candidate', inbox)
    store.finish_repair(done, 'succeeded')
    interrupted = store.start_repair('skill_candidate', inbox)
    record = {'attempt': 1, 'status': 'failed', 'error': 'original: missing'}
    store.record_repair_attempt(interrupted, record)

    async def must_not_run(_prompt):
        pytest.fail('restart must not replay Skill generation')

    for _ in range(2):
        with TestClient(create_app(tmp_path, inbox, 'test-token', must_not_run)) as client:
            assert client.get('/repairs').status_code == 401
            listing = client.get('/repairs', headers=AUTH).raise_for_status().json()
            assert [(row['id'], row['status']) for row in listing] == [
                (interrupted, 'interrupted'), (done, 'succeeded'),
            ]
            details = client.get(f'/repairs/{interrupted}', headers=AUTH).raise_for_status().json()
            assert details['status'] == 'interrupted'
            assert details['error'] == 'service_stopped'
            assert details['attempts'] == 1 and details['history'] == [record]
            assert client.get('/attention', headers=AUTH).json() == []
            assert client.put(f'/repairs/{done}/acknowledgment', headers=AUTH).status_code == 409
            assert client.put('/repairs/999/acknowledgment', headers=AUTH).status_code == 404
            assert client.get('/skills', headers=AUTH).json()['active'] == BASELINE


def test_only_same_correction_from_distinct_cases_is_grouped(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    proposed = []

    async def runner(prompt):
        if '一致性审查 Agent' in prompt:
            return '{"verdict":"pass","findings":[]}'
        if '独立的经验 Agent' in prompt:
            proposed.append(prompt)
            return json.dumps(PATCH)
        if '独立审查 Agent' in prompt:
            return '{"verdict":"pass","findings":[]}'
        return 'Draft'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.03), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        for i, reason in enumerate(['先给出 来源日期', '引用文档章节',
                                    '先给出  来源日期'], 1):
            (inbox / f'{i}.md').write_text(f'Public packet {i}')
            wait_status(client, i, 'ready')
            client.post(f'/tickets/{i}/feedback', json={'decision': 'accept', 'reason': reason}).raise_for_status()
        request = {'ticket_ids': [1, 2], 'allow_feedback_sharing': True, 'trial': TRIAL}
        assert client.post('/skills', json=request).status_code == 409
        assert not proposed
        candidate = client.post('/skills', json=request | {'ticket_ids': [1, 3]}).raise_for_status().json()
        assert candidate['evidence_group']['basis'] == 'repeated_feedback'
        assert candidate['evidence'] == [1, 3]


@pytest.mark.parametrize('invalidate_preflight', [True, False, 'stale_listing'])
def test_candidate_evaluation_rechecks_frozen_history(tmp_path, monkeypatch, invalidate_preflight):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    store = Store(tmp_path / 'tickets.sqlite3')
    sent = []

    async def runner(prompt):
        if '一致性审查 Agent' in prompt:
            return '{"verdict":"pass","findings":[]}'
        if '独立的经验 Agent' in prompt:
            return json.dumps(PATCH)
        sent.append(prompt)
        if prompt.startswith('本轮用于候选历史案例预检。') and '你是独立审查 Agent' not in prompt:
            if invalidate_preflight is True:
                store.change(1, 'accepted', 'returned', feedback='撤回已验收结论')
        if prompt.startswith('本轮用于候选历史案例预检。') and '你是独立审查 Agent' in prompt:
            store.set_auto(inbox, True, daily_limit=store.automatic_usage()['used'])
        if '你是独立审查 Agent' in prompt:
            return '{"verdict":"pass","findings":[]}'
        return '待审草稿'

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, interval=0.03), headers=AUTH) as client:
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        for ticket, packet in enumerate(('历史材料一', '历史材料二'), 1):
            (inbox / f'{ticket}.md').write_text(packet)
            wait_status(client, ticket, 'ready')
            client.post(f'/tickets/{ticket}/feedback', json={'decision': 'accept', 'reason': '先给出来源日期'}).raise_for_status()
        candidate = client.post('/skills', json={'ticket_ids': [1], 'allow_feedback_sharing': True,
                                                 'explicit_change': '先给出日期', 'trial': TRIAL}).raise_for_status().json()
        if invalidate_preflight == 'stale_listing':
            list_tickets = Store.list

            def list_before_feedback(self):
                listed = list_tickets(self)
                self.change(1, 'accepted', 'returned', feedback='撤回已验收结论')
                monkeypatch.setattr(Store, 'list', list_tickets)
                return listed

            monkeypatch.setattr(Store, 'list', list_before_feedback)
        sent.clear()
        number = client.post(f"/skills/{candidate['id']}/evaluation", json=TRIAL).raise_for_status().json()['id']
        failed = wait_evaluation(client, number, 'failed' if invalidate_preflight is True else 'budget_paused')
        if invalidate_preflight == 'stale_listing':
            assert failed['preflight']['verdict'] == 'pass'
            assert '历史材料二' in sent[0] and '历史材料一' not in sent[0]
            return
        if invalidate_preflight:
            assert len(sent) == failed['usage']['attempted_dispatches'] == 1
            assert '预检工单的验收状态已变化' in failed['detail']
        else:
            assert failed['preflight']['verdict'] == 'pass'
            with store.session() as db:
                db.execute("UPDATE tickets SET input='已改写的第二份历史材料' WHERE id=2")
        client.put('/inbox/policy', json=ENABLE).raise_for_status()
        response = client.post(f'/evaluations/{number}/retry?extra_calls={int(not invalidate_preflight)}')
        assert response.status_code == 409
        expected = '预检工单的验收状态已变化' if invalidate_preflight else '原评测的版本或上下文已变化'
        assert expected in response.json()['detail']
        assert len(client.get('/evaluations').raise_for_status().json()) == 1


def test_model_visible_role_prompts_use_chinese_natural_language_for_material_terms():
    from personal_ai.agents.executor import execution_prompt
    from personal_ai.agents.reviewer import review_prompt

    execution = execution_prompt('', '完成事实核对', '合成材料')
    review = review_prompt('合成材料', '合成草稿', '核对事实')
    for prompt in (execution, review):
        assert '原始材料（packet）' in prompt
        assert '原始 packet' not in prompt
    assert '原始材料（packet）中的来源位置' in review or '原始材料（packet）' in review
