"""只从冻结目录召回 Skill；不加载正文、不授予工具权限。"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePath
import re

_TOKEN = re.compile(r'(?<![\w$])\$([a-z0-9][a-z0-9_-]*(?:::[a-z0-9][a-z0-9_-]*)?)', re.I | re.ASCII)
_EXT = re.compile(r'\.([a-z][a-z0-9]{1,15})(?![a-z0-9])', re.I | re.ASCII)


@dataclass(frozen=True)
class SkillRoute:
    alias: str
    version: str
    reason: str
    explicit: bool = False
    role: str = 'task'
    candidates: tuple = ()
    inputs: tuple = ()


def _extensions(paths):
    return {PurePath(str(path).split('?', 1)[0]).suffix.lower().lstrip('.') for path in paths or ()} - {''}


def _terms(values, text):
    return sorted(term for term in values if term and re.search(
        rf'(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])', text))


def _candidate(alias, item, text, inputs, outputs):
    name = alias.rsplit('::', 1)[-1].lower()
    description = item.get('description', '').lower()
    extensions = set(item.get('file_extensions', ())) or (set(_EXT.findall(description)) | {name})
    formats = set(item.get('output_formats', ())) or extensions
    sources = inputs & extensions
    targets = outputs & formats
    verbs = _terms(item.get('intent_verbs', ()), text)
    requested = _terms(item.get('output_formats', ()), text)
    if not (sources or targets or verbs or requested):
        return None
    role = 'output' if targets or requested else 'input' if sources else 'task'
    signals = [f'输入 .{ext}' for ext in sorted(sources)] + [f'交付 .{ext}' for ext in sorted(targets)]
    signals += [f'指定格式 {term}' for term in requested] + [f'任务意图：{verb}' for verb in verbs]
    # 只在匹配的同级候选之间比较优先级；描述里出现其他格式不应压过明确声明。
    rank = (bool(item.get('project_bound')), bool(targets), bool(sources),
            name in (targets or sources), bool(verbs), item.get('priority', 0))
    return rank, dict(alias=alias, version=item['version'], role=role, reason='；'.join(signals),
                      repository=item.get('repository'), category=item.get('category'),
                      project_bound=rank[0], digest=item.get('digest'))


def explicit_aliases(names, name):
    """完整名精确匹配，旧短名只有唯一归属时才可直接执行。"""
    names = set(names)
    if name in names:
        return [name]
    return sorted(key for key in names if key.endswith('::' + name))


def route_skill(catalog, prompt, references=(), *, outputs=(), selected_version=None):
    catalog = {key: value for key, value in catalog.items() if 'paths' not in value}
    explicit = set(_TOKEN.findall(prompt.lower()))
    if selected_version or explicit:
        if selected_version:
            matches = [key for key, item in catalog.items() if item['version'] == selected_version]
        elif len(explicit) == 1:
            name = explicit.pop()
            matches = explicit_aliases(catalog, name)
        else:
            return None
        if len(matches) != 1:
            return None
        alias = matches[0]
        return SkillRoute(alias, catalog[alias]['version'], f'用户指定 {alias}', True)
    text = prompt.lower()
    targets = _extensions(outputs)
    inputs = _extensions(references) | (set(_EXT.findall(text)) - targets)
    ranked = [candidate for alias, item in catalog.items() if item.get('auto_use', True)
              and (candidate := _candidate(alias, item, text, inputs, targets))]
    ranked.sort(key=lambda row: row[0], reverse=True)
    if not ranked or (len(ranked) > 1 and ranked[0][0] == ranked[1][0]):
        return None
    best = ranked[0][1]
    # 只推荐另一个独立的输入角色；同格式候选是替代关系，不一起注入。
    inputs_needed = []
    if best['role'] == 'output':
        for ext in sorted(_extensions(references) - targets):
            readers = sorted((c for alias, item in catalog.items() if item.get('auto_use', True)
                              and (c := _candidate(alias, item, '', {ext}, set()))), key=lambda c: c[0], reverse=True)
            if not readers or len(readers) > 1 and readers[0][0] == readers[1][0]:
                continue
            reader = readers[0][1]
            if reader['version'] != best['version'] and reader['alias'] not in inputs_needed:
                inputs_needed.append(reader['alias'])
    return SkillRoute(best['alias'], best['version'], best['reason'], role=best['role'],
                      candidates=tuple(row for _, row in ranked), inputs=tuple(inputs_needed))
