"""Bind a registered source to pinned Skills and a delivery format."""
import json

from ..skills.scheduled.declarations import declaration
from ..persistence.database import StateConflict
from ..skills.scheduled.catalog import SOURCES
from ..skills.scheduled.profiles import packaged_document, packaged_prompt
from ..skills.scheduled.web import WebResearch  # compatibility for existing callers


def report_sources(directory, catalog=None):
    entries = SOURCES if catalog is None else catalog
    return {key: entry.factory(directory) for key, entry in entries.items()}


def bind_source(skills, entry, spec):
    spec['declaration_version'] = 1
    if spec.get('skill'):
        try:
            document = skills.check(spec['skill'])
            profile = declaration(document)
        except ValueError as error:
            raise StateConflict(str(error)) from error
        if profile:
            if profile['source'] != entry.key:
                raise StateConflict('这项技能需要不同的资料，请重新确认。')
            spec['delivery_profile'] = profile
    if entry.collector:
        processor = spec.pop('processor', None)
        if not processor or not spec.get('delivery_profile') or not processor.get('script'):
            raise StateConflict('请先安装支持这项采集的个人技能，再确认采集权限。')
        if any(processor.get(k) != spec['skill'][k] for k in ('alias', 'version', 'digest')):
            raise StateConflict('处理脚本与所选技能版本不同，请重新确认。')
        skills.check(processor)
        spec.update(sampling=processor, transform=processor)
    execution = entry.execution(spec)
    spec.update(source_revision=entry.revision, profile_resolved=True)
    scripts = {}
    for field in ('transform', 'sampling'):
        name = getattr(execution, field)
        if name:
            if name not in scripts:
                scripts[name] = skills.install_template(name)
            spec[field] = scripts[name]
    if not spec.get('skill') and execution.writer:
        spec['skill'] = skills.install_template(execution.writer, script=False)


def model_request(skills, spec, source, entry, inputs):
    prompt = spec['text']
    if entry:
        execution = entry.execution(spec)
        prompt = source.prompt(spec, inputs)
        if execution.protocol:
            prompt += '\n' + packaged_document(execution.protocol).strip()
            if sections := spec.get('delivery_profile', {}).get('sections'):
                prompt += '\n每项 kind 使用下列栏目键名，遵守 min 和 max 篇数及 primary 一手资料要求。\n' + json.dumps(sections, ensure_ascii=False)
        spec['compact_search'] = execution.indexed
        if not spec.get('skill') and execution.writer and not spec.get('profile_resolved'):
            # Before plan pinning, the bundled instructions were read at run time.
            prompt = packaged_prompt(execution.writer) + '\n' + prompt
    if binding := spec.get('skill'):
        prompt = skills.prompt(binding, prompt)
    return prompt


def render_result(source, execution, spec, reply, pages, verify):
    inputs = spec['inputs']
    if 'missing' in inputs:
        return 'insufficient', inputs['missing']
    if execution.markdown:
        if not reply.strip():
            return 'failed', '未收到有效的报告内容。'
        return 'completed', reply.strip()
    try:
        data = json.loads(reply.strip().removeprefix('```json').removesuffix('```').strip())
    except (ValueError, RecursionError):
        data = {}
    args = spec, inputs, data if isinstance(data, dict) else {}, pages, verify
    result = execution.render(*args) if execution.render else None
    if result is None:
        result = source.render(*args)
    status, content = result
    if status not in ('completed', 'empty', 'insufficient', 'failed') or not isinstance(content, str) or not content.strip():
        raise ValueError('无效的报告结果')
    return result
