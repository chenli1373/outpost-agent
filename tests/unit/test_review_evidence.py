import copy
import json

import pytest
from pydantic import ValidationError

from personal_ai.agents.reviewer import Review, ReviewFormat
from personal_ai.agents.review_evidence import evidence_documents


def documents(draft='## 风险\n| 04 | 真实输入未验证 |'):
    return evidence_documents(draft, '04 仅验证 demo，真实输入未验证。', '风险须保留原始记录中的状态。')


def response(docs):
    def citation(source, line):
        return {'source': source, 'sha256': docs[source]['sha256'], 'start_line': line, 'end_line': line,
                'quote': docs[source]['lines'][line - 1]}
    return {'verdict': 'revise', 'findings': ['检查04风险的状态表述。'], 'evidence': [
        {'finding_index': 0, 'kind': 'statement', 'draft': citation('draft', 2), 'basis': citation('packet', 1)}]}


def test_review_validates_current_sources_and_keeps_evidence_readable():
    docs = documents()
    raw = json.dumps(response(docs))
    result = ReviewFormat().parse(raw, documents=docs)
    assert result.evidence[0].draft.quote == '| 04 | 真实输入未验证 |'
    assert Review.model_validate_json(result.model_dump_json()) == result


@pytest.mark.parametrize('fault,code', [
    ('missing_evidence', 'review_evidence_coverage'), ('duplicate', 'review_evidence_coverage'),
    ('index', 'review_evidence_coverage'), ('old_version', 'review_evidence_version'),
    ('quote', 'review_evidence_quote'), ('range', 'review_evidence_range'),
    ('source', 'review_evidence_source'), ('missing_expected', 'review_evidence_expected'),
])
def test_review_rejects_invalid_evidence_without_dropping_findings(fault, code):
    docs = documents()
    payload = response(docs)
    item = payload['evidence'][0]
    if fault == 'missing_evidence':
        payload.pop('evidence')
    elif fault == 'duplicate':
        payload['evidence'].append(copy.deepcopy(item))
    elif fault == 'index':
        item['finding_index'] = 1
    elif fault == 'old_version':
        item['draft']['sha256'] = documents('旧稿')['draft']['sha256']
    elif fault == 'quote':
        item['draft']['quote'] = '稿件没有04风险行'
    elif fault == 'range':
        item['draft']['end_line'] = 99
    elif fault == 'source':
        item['basis']['source'] = 'draft'
    else:
        item['kind'] = 'missing'
    with pytest.raises(ValidationError) as error:
        ReviewFormat().parse(json.dumps(payload), documents=docs)
    assert code in [item['type'] for item in error.value.errors()]


def test_missing_claim_validates_scope_without_claiming_semantic_correctness():
    docs = documents()
    payload = response(docs)
    item = payload['evidence'][0]
    item['kind'] = 'missing'
    item['expected'] = '04风险行'
    item['draft'].pop('quote')
    payload['findings'] = ['缺少04风险行。']
    # 范围真实但指控错误：程序校验不能冒充独立语义审查。
    result = ReviewFormat().parse(json.dumps(payload), documents=docs)
    assert result.verdict == 'revise'


def test_legacy_review_remains_readable_but_not_valid_for_new_request():
    raw = '{"verdict":"revise","findings":["原历史意见"]}'
    assert Review.model_validate_json(raw).findings == ['原历史意见']
    with pytest.raises(ValidationError):
        ReviewFormat().parse(raw, documents=documents())
    assert ReviewFormat().parse('{"verdict":"pass","findings":[]}', documents=documents()).model_dump() == {
        'verdict': 'pass', 'findings': []}


def test_short_quote_is_bound_to_the_named_lines():
    docs = documents()
    payload = response(docs)
    payload['evidence'][0]['basis']['quote'] = '仅验证 demo'
    assert ReviewFormat().parse(json.dumps(payload), documents=docs).verdict == 'revise'


def test_format_unwrap_does_not_bypass_evidence_validation():
    raw = '```json\n{"verdict":"revise","findings":["没有引用"]}\n```'
    with pytest.raises(ValidationError):
        ReviewFormat(operation='unwrap_json_fence').parse(raw, documents=documents())


def test_rereview_rejects_evidence_from_the_initial_draft():
    import asyncio
    from personal_ai.agents.reviewer import ReviewFormatError, assess_artifact

    initial = '## 风险\n| 04 | 真实输入未验证 |'
    revised = '## 风险\n| 04 | 真实输入仍待验证 |'
    old_response = response(documents(initial))
    stages = []

    async def send(stage, render):
        prompt = render(json.dumps({'packet': '04 仅验证 demo，真实输入未验证。'}))
        stages.append(stage)
        if stage == 'Execution':
            return initial
        if stage == 'Revision':
            return revised
        assert 'evidence_sources' in prompt
        if stage == 'Re-review':
            assert initial not in prompt
            assert '真实输入仍待验证' in prompt
        return json.dumps(old_response)

    with pytest.raises(ReviewFormatError) as error:
        asyncio.run(assess_artifact(send, 'Skill', checks='风险须保留原始记录中的状态。',
                                   evidence_packet='04 仅验证 demo，真实输入未验证。'))
    assert error.value.stage == 'Re-review'
    assert error.value.diagnosis == 'review_evidence_version'
    assert stages == ['Execution', 'Review', 'Revision', 'Re-review']


def test_fence_diagnosis_does_not_offer_unwrap_as_fix_for_missing_evidence():
    from personal_ai.agents.reviewer import can_unwrap_json_fence

    raw = '```json\n{"verdict":"revise","findings":["没有引用"]}\n```'
    assert can_unwrap_json_fence(raw)
    assert not can_unwrap_json_fence(raw, documents=documents())


def test_prompt_shows_explicit_line_numbers_without_altering_source_text():
    from personal_ai.agents.review_evidence import evidence_prompt

    docs = documents()
    hint, rendered = evidence_prompt(json.dumps({'packet': '将被来源快照替代', 'confirmed_context': []}), docs)
    payload = json.loads(rendered)
    assert 'packet' not in payload
    assert payload['confirmed_context'] == []
    source = payload['evidence_sources']['draft']
    assert source['sha256'] == docs['draft']['sha256']
    assert source['lines'] == [
        {'line': 1, 'text': '## 风险'}, {'line': 2, 'text': '| 04 | 真实输入未验证 |'}]
    assert 'line' in hint and 'text' in hint
    assert docs['draft']['lines'][0] == '## 风险'


def test_evidence_payload_is_compact_without_losing_lines_or_hashes():
    from personal_ai.agents.review_evidence import evidence_documents, evidence_prompt

    docs = evidence_documents('## 摘要\n\n- 含 空格 与 "引号"。\n', '记录\n\n下一行', '保留 全部规则')
    _, rendered = evidence_prompt(json.dumps({'packet': '记录', '交付阶段': '草稿'}), docs)
    data = json.loads(rendered)
    assert rendered == json.dumps(data, ensure_ascii=False, separators=(',', ':'))
    for name, original in docs.items():
        actual = data['evidence_sources'][name]
        assert actual['sha256'] == original['sha256']
        assert actual['lines'] == [{'line': i, 'text': text} for i, text in enumerate(original['lines'], 1)]


def test_compact_evidence_lines_round_trip_without_changing_citation_documents():
    from copy import deepcopy
    from personal_ai.agents.review_evidence import evidence_documents, evidence_prompt
    docs = evidence_documents('第一行\n\n含\t制表符的一行', '原始材料', '批准规则')
    before = deepcopy(docs)
    hint, encoded = evidence_prompt('{}', docs, compact=True)
    data = json.loads(encoded)
    assert '制表符' in hint
    for source, document in docs.items():
        packed = data['evidence_sources'][source]
        assert packed['sha256'] == document['sha256']
        rows = [line.split('\t', 1) for line in packed['lines'].split('\n')]
        assert rows == [[str(i), text] for i, text in enumerate(document['lines'], 1)]
    assert docs == before


def test_schema_compaction_preserves_properties_named_title_and_all_validation_keywords():
    from personal_ai.agents.reviewer import _without_schema_titles
    schema = {'title': '外层说明', 'type': 'object', 'required': ['title'],
              'properties': {'title': {'title': '字段说明', 'type': 'string', 'minLength': 1}}}
    assert _without_schema_titles(schema) == {
        'type': 'object', 'required': ['title'], 'properties': {'title': {'type': 'string', 'minLength': 1}}}
    assert schema['title'] == '外层说明'
