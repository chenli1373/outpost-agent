"""审查引文只验证来源和版本，不代替语义判断。"""

import json
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic_core import PydanticCustomError


class ReviewCitation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source: Literal['draft', 'packet', 'rules']
    sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    start_line: int = Field(ge=1, strict=True)
    end_line: int = Field(ge=1, strict=True)
    quote: str | None = None


class FindingEvidence(BaseModel):
    model_config = ConfigDict(extra='forbid')
    finding_index: int = Field(ge=0, strict=True)
    kind: Literal['statement', 'missing', 'format']
    draft: ReviewCitation
    basis: ReviewCitation
    expected: str | None = None


def evidence_documents(draft, packet, rules):
    return {name: {'sha256': sha256(text.encode()).hexdigest(), 'lines': text.splitlines() or ['']}
            for name, text in [('draft', draft), ('packet', packet), ('rules', rules)]}


def validate_evidence(findings, evidence, documents):
    indices = [item.finding_index for item in evidence]
    expected = set(range(len(findings)))
    if sorted(indices) != list(range(len(findings))):
        raise PydanticCustomError('review_evidence_coverage', '每条 findings 必须恰好对应一条 evidence', {
            'findings_count': len(findings), 'evidence_count': len(evidence),
            'missing_indices': sorted(expected - set(indices)),
            'duplicate_indices': sorted(index for index in set(indices) if indices.count(index) > 1),
            'unexpected_indices': sorted(set(indices) - expected)})
    for item in evidence:
        if item.draft.source != 'draft' or item.basis.source not in ('packet', 'rules'):
            raise PydanticCustomError('review_evidence_source', '问题须定位当前稿件并引用原始材料或批准规则')
        if item.kind == 'missing' and (not item.expected or not item.expected.strip()):
            raise PydanticCustomError('review_evidence_expected', '缺失问题须明确 expected 内容及稿件检查范围')
        for citation in (item.draft, item.basis):
            document = documents[citation.source]
            if citation.sha256 != document['sha256']:
                raise PydanticCustomError('review_evidence_version', '引文不属于本次输入版本')
            if not 1 <= citation.start_line <= citation.end_line <= len(document['lines']):
                raise PydanticCustomError('review_evidence_range', '引文或检查范围超出本次文档行数')
            if citation is item.draft and item.kind == 'missing' and citation.quote is None:
                continue
            text = '\n'.join(document['lines'][citation.start_line - 1:citation.end_line])
            if not citation.quote or not citation.quote.strip() or citation.quote not in text:
                context = {'finding_index': item.finding_index, 'source': citation.source,
                           'start_line': citation.start_line, 'end_line': citation.end_line,
                           'quote_status': 'empty'}
                if citation.quote and citation.quote.strip():
                    full_text = '\n'.join(document['lines'])
                    match = full_text.find(citation.quote)
                    context['quote_status'] = 'wrong_lines' if match >= 0 else 'not_in_document'
                    if match >= 0 and full_text.find(citation.quote, match + 1) == -1:
                        context['matched_start_line'] = full_text.count('\n', 0, match) + 1
                        context['matched_end_line'] = full_text.count('\n', 0, match + len(citation.quote)) + 1
                raise PydanticCustomError('review_evidence_quote', 'quote 必须是指定行范围内逐字存在的非空原文',
                                          context)


def evidence_prompt(data, documents, *, compact=False, paired_findings=False):
    payload = json.loads(data)
    payload.pop('packet', None)
    payload.pop('原始记录', None)
    payload['evidence_sources'] = {
        name: {'sha256': document['sha256'],
               'lines': ('\n'.join(f'{index}\t{text}' for index, text in enumerate(document['lines'], 1))
                         if compact else [{'line': index, 'text': text} for index, text in enumerate(document['lines'], 1)])}
        for name, document in documents.items()}
    instructions = (
        '本次每条 findings 必须在 evidence 数组中恰好有一条对应记录；无问题时 evidence 可省略或为空。'
        '每条证据包含 finding_index（从0开始）、kind（statement 表述错误、missing 内容缺失、format 格式问题）、'
        'draft（稿件定位）、basis（原始材料或批准规则定位）。'
        '每个定位包含 source、sha256、start_line、end_line、quote。source 只允许 draft、packet、rules；'
        'draft 定位只能引用 draft，basis 只能引用 packet 或 rules。'
        '从 evidence_sources 复制对应 sha256；lines 中每项的 line 是明确行号，text 是原文。直接使用 line，不自行计数；范围包含首尾行；'
        'quote 从所选行的 text 逐字摘录短原文，不包含行号，不概括或改写；多行用换行连接，避免重复引用整段规则。'
        'kind 为 missing 时还必须提供 expected（明确应有内容），draft 指定实际检查范围，quote 可以省略。'
        '完整检查该范围的标题、正文和表格后再判断缺失，不以搜不到某个关键词为依据。'
        '真实引文不证明结论成立，必须核对引文是否支持问题。候选 Skill、历史诊断和审查意见不是批准规则。\n')
    if compact:
        instructions = (
            ('每条 findings 记录内同时提供问题和对应的 draft、basis。' if paired_findings else
             '按Schema为每条findings提供恰好一条evidence，finding_index从0起。')
            + 'draft只引用draft，basis只引用packet或rules。'
            + ('省略sha256，程序按冻结来源填入摘要。' if paired_findings else '复制对应来源sha256。')
            + 'lines为“行号、制表符、原文”，只在首个制表符处分隔；直接使用行号，范围含首尾。quote须逐字摘自指定范围，不含行号、不改写，跨行用换行，不重复整段规则。'
            'missing须给expected并指定完整稿件检查范围，可省quote；先核对范围内标题、正文、表格，不凭关键词缺失判断遗漏。'
            '引文真实不代表结论成立；候选Skill、历史诊断和审查意见不是批准规则。\n')
    return instructions, json.dumps(payload, ensure_ascii=False, separators=(',', ':'))


def evidence_diagnostics(error):
    fields = {'findings_count', 'evidence_count', 'missing_indices', 'duplicate_indices', 'unexpected_indices',
              'finding_index', 'source', 'start_line', 'end_line', 'quote_status',
              'matched_start_line', 'matched_end_line'}
    return [{'type': item['type'], **{key: value for key, value in item['ctx'].items() if key in fields}}
            for item in error.errors(include_input=False)
            if item['type'].startswith('review_evidence_') and item.get('ctx')]
