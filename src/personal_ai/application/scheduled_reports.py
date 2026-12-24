"""Bind a registered source to pinned Skills and a delivery format."""
import json

from ..skills.scheduled.declarations import declaration
from ..persistence.database import StateConflict
from ..skills.scheduled.catalog import SOURCES
from ..skills.scheduled.contracts import REPORT_STATES, ReportState, gap_state
from ..skills.scheduled.profiles import packaged_document


def report_sources(directory, catalog=None):
    entries = SOURCES if catalog is None else catalog
    return {key: entry.factory(directory) for key, entry in entries.items()}


def bind_source(skills, entry, spec):
    if spec.get('skill'):
        try:
            document = skills.check(spec['skill'])
            profile = declaration(document, sources={entry.key: entry})
        except ValueError as error:
            raise StateConflict(str(error)) from error
        if profile:
            if profile['source'] != entry.key:
                raise StateConflict('这项技能需要不同的资料，请重新确认。')
            spec['delivery_profile'] = profile
    if entry.collector:
        processor = spec.pop('processor', None)
        binding = spec.get('skill')
        if (not isinstance(processor, dict) or not processor.get('script')
                or not isinstance(binding, dict) or not spec.get('delivery_profile')):
            raise StateConflict('请先安装支持这项采集的个人技能，再确认采集权限。')
        if any(k not in binding or processor.get(k) != binding[k] for k in ('alias', 'version', 'digest')):
            raise StateConflict('处理脚本与所选技能版本不同，请重新确认。')
        skills.check(processor)
        spec.update(sampling=processor, transform=processor)
    spec['source_revision'] = entry.revision


def model_request(skills, spec, source, entry, inputs):
    prompt = spec['objective']
    if entry:
        execution = entry.execution(spec)
        prompt = source.prompt(spec, inputs) + '\n定时任务要求：\n' + spec['objective']
        if execution.protocol:
            prompt += '\n' + packaged_document(execution.protocol).strip()
            if sections := spec.get('delivery_profile', {}).get('sections'):
                prompt += '\n每项 kind 使用下列栏目键名，遵守 min 和 max 篇数及 primary 一手资料要求。\n' + json.dumps(sections, ensure_ascii=False)
        spec['compact_search'] = execution.indexed
    if binding := spec.get('skill'):
        prompt = skills.prompt(binding, prompt)
    return prompt


def render_result(source, execution, spec, reply, pages, verify):
    inputs = spec['inputs']
    if state := gap_state(inputs):
        missing = inputs.get('missing')
        # Waiting for a baseline, collection failure and plain shortfalls stay distinguishable.
        return state, missing if isinstance(missing, str) and missing.strip() else '本期数据未就绪，无法生成报告。'
    if execution.markdown:
        if not reply.strip():
            return ReportState.FAILED, '未收到有效的报告内容。'
        return ReportState.COMPLETED, reply.strip()
    try:
        data = json.loads(reply.strip().removeprefix('```json').removesuffix('```').strip())
    except (ValueError, RecursionError):
        data = {}
    args = spec, inputs, data if isinstance(data, dict) else {}, pages, verify
    result = execution.render(*args) if execution.render else None
    if result is None:
        result = source.render(*args)
    status, content = result
    if not isinstance(status, str) or status not in REPORT_STATES or not isinstance(content, str):
        raise ValueError('无效的报告结果')
    if not content.strip():
        # An empty report never counts as a normal completion; keep the explicit empty state.
        if status == ReportState.EMPTY:
            return status, '本期没有可交付的内容。'
        return ReportState.FAILED, '未收到有效的报告内容。'
    return status, content
