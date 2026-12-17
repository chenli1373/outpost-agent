"""Optional mechanical checks in a frozen acceptance.md front matter."""
from functools import partial

from ..artifacts.markdown_layout import layout_findings
from .loader import parse


def artifact_rules(document):
    rules = document.get('acceptance_rules')
    if not rules or not rules['text'].startswith(('---\n', '---\r\n')):
        return None
    raw = parse(rules['text']).metadata.get('artifact_checks')
    if raw is None:
        return None
    if not isinstance(raw, dict) or not raw or raw.keys() - {'sections', 'text_checks', 'section_checks'}:
        raise ValueError('请检查验收规则中的栏目和文字要求')
    from ..agents.experience import SkillValidationCase
    case = SkillValidationCase(name='交付', condition='每次交付', delivery='草稿', **raw)
    return case.model_dump(include=set(raw), exclude_none=True)


def checker(rules):
    return partial(layout_findings, layout=rules.get('sections'), section_checks=rules.get('section_checks'),
                   text_checks=rules.get('text_checks'))


def instructions(rules):
    if not rules:
        return ''
    lines = []
    if rules.get('sections'):
        lines.append('正文严格按顺序只写以下 Markdown 二级标题和对应内容。不要另加开场、结语或附注。')
    for field in ('sections', 'section_checks'):
        for section in rules.get(field, []):
            structure = section['structure']
            if structure == '列表':
                structure = '每条以“- ”开头，不混入独立段落'
            if section['columns']:
                structure += '，列顺序为' + '、'.join(section['columns'])
            lines.append(f"## {section['heading']}（{structure}，括号说明不写入标题）")
    return '\n'.join(lines)
