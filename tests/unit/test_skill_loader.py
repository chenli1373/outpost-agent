from pathlib import Path

import pytest

from personal_ai.skills.loader import (SkillFormatError, dependency_snapshot, load, parse,
                                       validate_dependency_snapshot)
from personal_ai.capabilities import ToolRegistry
from personal_ai.persistence.database import StateConflict


def test_legacy_skill_without_metadata_remains_usable(tmp_path):
    path = tmp_path / 'SKILL.md'
    path.write_text('# legacy\n\nFollow this SOP.\n', encoding='utf-8')
    document = load(path)
    assert document.metadata == {}
    assert document.dependencies == {'capabilities': []}
    assert document.markdown == '# legacy\n\nFollow this SOP.\n'


def test_optional_metadata_is_parsed_without_changing_body(tmp_path):
    path = tmp_path / 'SKILL.md'
    path.write_text('---\nid: project-weekly\nversion: 1.0.0\ninputs: [markdown_records]\nreview_required: true\n---\n# 周报\n',
                    encoding='utf-8')
    document = load(path)
    assert document.metadata == {
        'id': 'project-weekly', 'version': '1.0.0', 'inputs': ['markdown_records'], 'review_required': True,
    }
    assert document.markdown == '# 周报\n'
    assert document.dependencies == {'capabilities': []}


def test_skill_dependencies_are_normalized_into_a_snapshot():
    document = parse('---\n{"dependencies": {"capabilities": ["shell.command", "document.read", "shell.command"]}}\n---\nbody')
    assert document.dependencies == {'capabilities': ['document.read', 'shell.command']}
    assert dependency_snapshot({'dependencies': None}) == {'capabilities': []}


def test_invalid_skill_dependencies_are_rejected():
    with pytest.raises(SkillFormatError):
        parse('---\n{"dependencies": {"capabilities": ["", 3]}}\n---\nbody')


def test_skill_dependency_validation_only_checks_registry_membership(tmp_path):
    validate_dependency_snapshot({'capabilities': ['document.read']}, ToolRegistry())
    with pytest.raises(SkillFormatError, match='Unknown Skill capability dependency'):
        validate_dependency_snapshot({'capabilities': ['missing.capability']}, ToolRegistry())


@pytest.mark.parametrize('newline', ['\n', '\r\n'])
def test_unclosed_metadata_is_rejected(tmp_path, newline):
    path = tmp_path / 'SKILL.md'
    markdown = '---\nid: broken\n# missing close\n'.replace('\n', newline)
    path.write_text(markdown, encoding='utf-8')
    with pytest.raises(SkillFormatError):
        load(path)
    with pytest.raises(SkillFormatError):
        parse(markdown)


def test_skill_metadata_survives_version_persistence(tmp_path):
    from personal_ai.persistence.database import Store
    from personal_ai.personalization.memory import Memory
    from personal_ai.skills.registry import SkillVersions

    store = Store(tmp_path / 'state.sqlite3')
    Memory(store)
    versions = SkillVersions(store)
    candidate = '---\nid: candidate\nversion: 2.0.0\n---\n# changed\n'
    version = versions.propose('scope', versions.baseline, candidate, [], [])
    assert versions.get(version)['metadata'] == {'id': 'candidate', 'version': '2.0.0'}
    assert versions.get(version)['dependencies'] == {'capabilities': []}

    for metadata in ('{"dependencies": {"capabilities": ["missing.capability"]}}',
                     'dependencies:\n  capabilities: [missing.capability]'):
        with pytest.raises(StateConflict, match='Unknown Skill capability dependency'):
            versions.propose('scope', versions.baseline,
                             '---\n' + metadata + '\n---\n# changed', [], [])


def test_nested_skill_metadata_matches_v4_capability_package(tmp_path):
    from personal_ai.persistence.database import Store
    from personal_ai.personalization.memory import Memory
    from personal_ai.skills.registry import SkillVersions

    markdown = '''---
id: project-weekly
version: 1.0.0
kind: task_skill
scope: weekly
activation:
  explicit: true
  automatic: false
inputs: [markdown_records]
outputs: [markdown_report]
dependencies:
  capabilities: [document.read]
risk_level: low
review:
  required: true
limits:
  max_input_bytes: 100000
  max_output_tokens: 4000
---
# 周报候选
'''
    document = parse(markdown)
    assert document.metadata == {
        'id': 'project-weekly', 'version': '1.0.0', 'kind': 'task_skill', 'scope': 'weekly',
        'activation': {'explicit': True, 'automatic': False},
        'inputs': ['markdown_records'], 'outputs': ['markdown_report'],
        'dependencies': {'capabilities': ['document.read']}, 'risk_level': 'low',
        'review': {'required': True},
        'limits': {'max_input_bytes': 100000, 'max_output_tokens': 4000},
    }
    assert document.dependencies == {'capabilities': ['document.read']}
    assert document.markdown == '# 周报候选\n'
    store = Store(tmp_path / 'state.sqlite3')
    Memory(store)
    versions = SkillVersions(store)
    version = versions.propose('scope', versions.baseline, markdown, [], [])
    restored = SkillVersions(store).get(version)
    assert restored['metadata'] == document.metadata
    assert restored['dependencies'] == document.dependencies
    assert restored['markdown'] == document.markdown


@pytest.mark.parametrize('metadata', [
    'activation: true\n  explicit: true',
    'activation:\n  explicit: true\n automatic: false',
    ' activation: true',
    'activation:\n\texplicit: true',
    'id: first\nid: second',
    'activation:\n  explicit: true\n  explicit: false',
])
def test_ambiguous_skill_metadata_is_rejected(metadata):
    with pytest.raises(SkillFormatError):
        parse('---\n' + metadata + '\n---\n# 周报\n')


@pytest.mark.parametrize('metadata', [
    '{"id":"first","id":"second"}',
    '{"dependencies":{"capabilities":["document.read"],"capabilities":[]}}',
    '{"dependencies":{"capabilities":["document.read"]},"dependencies":{}}',
    '{"dependencies":{"capabilities":["document.read"]},}',
    '{"dependencies":invalid}',
])
def test_invalid_json_metadata_cannot_hide_declared_dependencies(tmp_path, metadata):
    from personal_ai.persistence.database import Store
    from personal_ai.personalization.memory import Memory
    from personal_ai.skills.registry import SkillVersions

    markdown = '---\n' + metadata + '\n---\n# 候选\n'
    with pytest.raises(SkillFormatError):
        parse(markdown)
    store = Store(tmp_path / 'state.sqlite3')
    Memory(store)
    skills = SkillVersions(store)
    with pytest.raises(StateConflict):
        skills.propose('scope', skills.baseline, markdown, [], [])
    assert [item['id'] for item in skills.list('scope')['items']] == [skills.baseline]


@pytest.mark.parametrize('newline', ['\n', '\r\n'])
@pytest.mark.parametrize('metadata', ['', 'dependencies:\n  capabilities: [document.read]\n'])
def test_front_matter_preserves_body_with_empty_or_nested_metadata(newline, metadata):
    body = '# 周报\n\n保留正文及其换行。\n'.replace('\n', newline)
    markdown = ('---\n' + metadata + '---\n').replace('\n', newline) + body
    document = parse(markdown)
    assert document.markdown == body
    assert document.metadata == ({'dependencies': {'capabilities': ['document.read']}} if metadata else {})
    assert document.dependencies == {'capabilities': ['document.read'] if metadata else []}


pytestmark = pytest.mark.usefixtures("legacy_personal_skills")


@pytest.mark.parametrize(('style', 'expected'), [
    ('>', '第一行 第二行\n第三段\n'),
    ('>-', '第一行 第二行\n第三段'),
    ('|', '第一行\n第二行\n\n第三段\n'),
    ('|-', '第一行\n第二行\n\n第三段'),
])
def test_multiline_description_preserves_body_and_other_metadata(style, expected):
    document = parse(f'''---
name: reader
description: {style}
  第一行
  第二行

  第三段

dependencies:
  capabilities: [document.read]
---
# 任务正文
''')
    assert document.metadata['description'] == expected
    assert document.metadata['name'] == 'reader'
    assert document.dependencies == {'capabilities': ['document.read']}
    assert document.markdown == '# 任务正文\n'


def test_yaml_metadata_with_dates_and_nested_lists_is_json_compatible():
    document = parse('''---
metadata:
  released: 2026-12-03
  entries:
  - name: local
    required: false
---
# 原样正文
''')
    assert document.metadata == {'metadata': {
        'released': '2026-12-03', 'entries': [{'name': 'local', 'required': False}],
    }}


@pytest.mark.parametrize('metadata', [
    '? [x, y]\n: value',
    '1: value',
    'payload: !!binary aGk=',
    'rating: .inf',
    'labels: &labels [*labels]',
    'labels: &labels [local]\nalias: *labels',
])
def test_yaml_metadata_incompatible_with_json_is_a_format_error(metadata):
    with pytest.raises(SkillFormatError):
        parse(f'---\n{metadata}\n---\n# 原样正文\n')
