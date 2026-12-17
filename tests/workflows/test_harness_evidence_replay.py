"""工程替身只验证回放门禁，不作为真实 RSI 验收。"""
import asyncio
import json

from personal_ai.agents.review_evidence import evidence_documents
from personal_ai.application.harness_repair import ReviewReplay, repair_review_format, verify_review_format
from personal_ai.persistence.database import Store

CHECKS = '按原始材料核对数字。'


def fixture(packet='库存为12箱。', draft='库存为20箱。'):
    return ReviewReplay(packet=packet, draft=draft, expected_verdict='revise', allow_public_evaluation=True)


def reply(replay):
    documents = evidence_documents(replay.draft, replay.packet, CHECKS)
    def citation(source):
        return dict(source=source, sha256=documents[source]['sha256'], start_line=1, end_line=1,
                    quote=documents[source]['lines'][0])
    return json.dumps(dict(verdict='revise', findings=['数字不符'], evidence=[dict(
        finding_index=0, kind='statement', draft=citation('draft'), basis=citation('packet'))]), ensure_ascii=False)


def test_replay_missing_evidence_cannot_pass_even_with_expected_verdict(tmp_path):
    store = Store(tmp_path / 'state.sqlite3')
    calls = []
    async def run(_id, _attempt, stage, prompt):
        calls.append((stage, prompt))
        if stage == 'Propose review format hint':
            return '{"hint":"逐条填写 evidence。"}'
        assert 'evidence_sources' in prompt
        return '{"verdict":"revise","findings":["数字错误"]}'
    result = asyncio.run(repair_review_format(store, tmp_path, fixture(), CHECKS, run, lambda: None,
                                              'test', require_evidence=True))
    assert result['error'] == 'review_format_repair_exhausted'
    assert len(result['history']) == result['attempts'] == 3
    baseline = result['history'][0]['baseline']
    assert baseline['status'] == 'invalid_review_response'
    assert baseline['evidence_issues'][0]['type'] == 'review_evidence_coverage'
    assert all(row['review_issues'] == ['review_evidence_coverage'] for row in result['history'])
    assert 'missing_indices' in calls[-2][1]


def test_independent_verification_checks_current_evidence_and_preserves_failure(tmp_path):
    store = Store(tmp_path / 'state.sqlite3')
    original = fixture()
    async def generate(_id, _attempt, stage, prompt):
        if stage == 'Baseline review':
            return '{"verdict":"revise","findings":["数字错误"]}'
        if stage == 'Propose review format hint':
            return '{"hint":"逐条填写 evidence。"}'
        return reply(original)
    candidate = asyncio.run(repair_review_format(store, tmp_path, original, CHECKS, generate, lambda: None,
                                                 'test', require_evidence=True))
    assert candidate['status'] == 'needs_review' and candidate['error'] is None
    fresh = fixture('原记录为30箱。', '现在有40箱。')
    async def verify(_id, _attempt, stage, prompt):
        assert fresh.packet in prompt and fresh.draft in prompt
        # 候选复用旧材料引文，即使 verdict 正确也不能算修复成功。
        return reply(original) if stage.endswith('candidate') else '{"verdict":"revise","findings":["错误"]}'
    result = asyncio.run(verify_review_format(store, tmp_path, fresh, CHECKS, verify, lambda: None,
                                             'test', candidate['id'], require_evidence=True))
    row, = result['history']
    assert row['comparison'] == 'both_failed'
    assert row['candidate']['status'] == 'invalid_review_response'
    assert row['baseline']['evidence_issues'][0]['type'] == 'review_evidence_coverage'


def test_valid_baseline_keeps_evidence_metadata_without_spending_repair_round(tmp_path):
    store = Store(tmp_path / 'state.sqlite3')
    source = fixture()
    async def run(_id, attempt, stage, prompt):
        assert attempt == 0 and stage == 'Baseline review'
        return reply(source)
    result = asyncio.run(repair_review_format(store, tmp_path, source, CHECKS, run, lambda: None,
                                              'test', require_evidence=True))
    assert result['error'] == 'review_format_failure_not_reproduced'
    assert result['attempts'] == 0
    baseline, = result['history']
    assert baseline['stage'] == 'baseline'
    assert baseline['verdict'] == 'revise'
    assert baseline['expected_verdict'] == 'revise'
    assert baseline['outcome'] == 'no_change_needed' and '无需修复' in baseline['explanation']
    assert baseline['verdict_matches_expected'] is True
    assert baseline['findings_count'] == baseline['evidence_count'] == 1
    assert baseline['evidence_required'] is True
    assert source.packet not in json.dumps(baseline, ensure_ascii=False)
    assert source.draft not in json.dumps(baseline, ensure_ascii=False)


def test_valid_format_does_not_hide_wrong_baseline_verdict(tmp_path):
    store = Store(tmp_path / 'state.sqlite3')
    async def run(_id, attempt, stage, prompt):
        assert stage == 'Baseline review'
        return '{"verdict":"pass","findings":[]}'
    result = asyncio.run(repair_review_format(store, tmp_path, fixture(), CHECKS, run, lambda: None,
                                              'test', require_evidence=True))
    assert result['attempts'] == 0
    assert result['error'] == 'review_format_failure_not_reproduced'
    baseline, = result['history']
    assert baseline['outcome'] == 'verdict_mismatch' and '放行' in baseline['explanation']
    assert baseline['verdict_matches_expected'] is False
    assert baseline['verdict'] == 'pass'
    assert baseline['evidence_count'] == 0
