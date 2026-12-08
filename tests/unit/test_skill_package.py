from pathlib import Path

import pytest

from personal_ai.skills import package as packages
from personal_ai.skills.loader import SkillFormatError
from personal_ai.skills.package import read_package


@pytest.fixture
def skill(tmp_path):
    root = tmp_path / 'skill'
    root.mkdir()
    (root / 'SKILL.md').write_bytes('---\r\nname: reader\r\n---\r\n# 中文\r\n'.encode())
    (root / 'references').mkdir()
    (root / 'references' / 'example.md').write_bytes(b'# Example\r\n')
    return root


def test_original_bytes_and_resources_are_frozen(skill):
    package = read_package(skill)
    assert package.document.metadata == {'name': 'reader'}
    assert {item.path: item.content for item in package.files} == {
        'SKILL.md': (skill / 'SKILL.md').read_bytes(),
        'references/example.md': b'# Example\r\n',
    }
    digest = package.digest
    assert digest == read_package(skill).digest
    (skill / 'references' / 'example.md').write_bytes(b'changed')
    assert package.digest == digest
    assert read_package(skill).digest != digest


def test_file_names_are_part_of_identity(skill):
    digest = read_package(skill).digest
    (skill / 'references' / 'example.md').rename(skill / 'references' / 'other.md')
    assert read_package(skill).digest != digest


@pytest.mark.parametrize('name', ['run.py', 'run.sh', 'run.mjs', 'LICENSE-MIT', '.gitignore', 'font.woff2'])
def test_scripts_and_resources_are_preserved_without_execution(skill, name):
    raw = b'#!/bin/sh\nprintf unexpected > SHOULD_NOT_EXIST\n'
    (skill / name).write_bytes(raw)
    package = read_package(skill)
    assert next(item.content for item in package.files if item.path == name) == raw
    assert not (skill / 'SHOULD_NOT_EXIST').exists()


@pytest.mark.parametrize('kind', ['root', 'file', 'directory', 'dangling'])
def test_symlinks_are_rejected(skill, tmp_path, kind):
    if kind == 'root':
        link = tmp_path / 'link'
        link.symlink_to(skill, target_is_directory=True)
        skill = link
    else:
        target = skill / 'references' if kind == 'directory' else tmp_path / 'private'
        if kind == 'file':
            target.write_bytes(b'private')
        (skill / 'link.md').symlink_to(target, target_is_directory=kind == 'directory')
    with pytest.raises(SkillFormatError):
        read_package(skill)


@pytest.mark.parametrize('content', [b'', b'\xff', b'---\nname: x\n'])
def test_invalid_primary_document_rejected(skill, content):
    (skill / 'SKILL.md').write_bytes(content)
    with pytest.raises(SkillFormatError):
        read_package(skill)


def test_missing_primary_document_rejected(skill):
    (skill / 'SKILL.md').unlink()
    with pytest.raises(SkillFormatError, match='缺少 SKILL.md'):
        read_package(skill)


@pytest.mark.parametrize('limit,value', [('MAX_ENTRIES', 2), ('MAX_FILE_BYTES', 8), ('MAX_PACKAGE_BYTES', 8)])
def test_limits_reject_entire_package(skill, monkeypatch, limit, value):
    monkeypatch.setattr(packages, limit, value)
    with pytest.raises(SkillFormatError, match='限制'):
        read_package(skill)


def test_null_in_directory_is_reported_as_invalid_input():
    with pytest.raises(SkillFormatError, match='空字符'):
        read_package(Path('bad\0path'))


@pytest.mark.parametrize('nested', [False, True])
def test_oversized_package_plan_shares_sources_without_losing_requirements(nested):
    from copy import deepcopy
    import json
    from personal_ai.agents.skill_package import _package_request
    from personal_ai.runtime.context import ContextBudget, ContextLimit
    source = {'source': 'workflow', 'feedback_index': None, 'quote': '完整规则不得删除。' * 100}
    plan = {'verdict': 'pass', 'findings': [], 'validation_cases': [
        {'name': f'检查{i}', 'condition': f'核对要求{i}', 'sources': [source],
         'delivery': '草稿', 'execution_group': '共同草稿'} for i in range(5)]}
    payload = {'validation_plan': plan, 'feedback': '保留明确反馈。'}
    if nested:
        payload = {'evidence': payload, 'repair_history': [{'error': '保留失败意见。'}]}
    original = deepcopy(payload)
    raw = _package_request('核查全部要求。\n', payload, None, '测试')
    budget = ContextBudget((len(raw.encode()) + 2) // 3 + 1024 + 4096 - 1, 4096)
    assert not budget.fits(raw)
    compact = _package_request('核查全部要求。\n', payload, budget, '测试')
    assert budget.fits(compact)
    restored = json.loads(compact.rsplit('\n', 1)[1])
    view = restored.get('evidence', restored)['validation_plan']
    catalog = view.pop('source_catalog')
    assert len(catalog) == 1
    for case in view['validation_cases']:
        case['sources'] = [catalog[index] for index in case.pop('source_refs')]
    assert restored == original == payload
    assert _package_request('核查全部要求。\n', payload, ContextBudget(100000, 4096), '测试') == raw
    with pytest.raises(ContextLimit):
        _package_request('核查全部要求。\n', payload, ContextBudget(2000, 1000), '测试')
