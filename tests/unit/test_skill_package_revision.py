import asyncio
import json

import pytest

from personal_ai.agents.skill_package import apply_package_patch, draft_package
from personal_ai.agents.experience import SkillPatchError, SkillEvidenceInsufficient
from personal_ai.runtime.context import ContextLimit
from personal_ai.skills.package import PackageFile, SkillPackage


@pytest.fixture
def package():
    return SkillPackage((
        PackageFile('SKILL.md', '---\r\nname: reader\r\n---\r\n# 导读\r\n写成长段。\r\n'.encode()),
        PackageFile('references/example.md', '# 示例\n写成长段。\n'.encode()),
        PackageFile('image.png', b'\x89PNG\x00\xff'),
    ))


def patch(path='SKILL.md', original='写成长段。', replacement='按主题分点。'):
    return {'path': path, 'original': original, 'replacement': replacement}


def apply(package, patches, paths=('SKILL.md', 'references/example.md')):
    return apply_package_patch(package, json.dumps({'patches': patches}, ensure_ascii=False), editable_paths=paths)


def test_multiple_files_change_atomically_without_modifying_original(package):
    before = package.digest
    candidate = apply(package, [patch(), patch('references/example.md')])
    assert package.digest == before
    assert '写成长段。' in package.files[0].content.decode()
    assert candidate.files[0].content == '---\r\nname: reader\r\n---\r\n# 导读\r\n按主题分点。\r\n'.encode()
    assert candidate.files[1].content == '# 示例\n按主题分点。\n'.encode()
    assert candidate.files[2] is package.files[2]
    assert candidate.digest != package.digest
    assert candidate.document.metadata == package.document.metadata
    assert candidate.document.dependencies == package.document.dependencies


@pytest.mark.parametrize('path', ['../SKILL.md', '/tmp/rules.md', 'rules.md', 'image.png', 'references/example.md'])
def test_model_cannot_expand_editable_paths(package, path):
    before = package.digest
    with pytest.raises(SkillPatchError, match='授权'):
        apply(package, [patch(), patch(path)], paths=('SKILL.md',))
    assert package.digest == before


@pytest.mark.parametrize('edits', [
    [patch(original='name: reader', replacement='name: other')],
    [patch(), patch()],
    [patch(replacement='写成长段。')],
    [patch(replacement='按主题分点。\n## 新标题')],
])
def test_preserves_existing_patch_and_metadata_guards(package, edits):
    with pytest.raises(SkillPatchError):
        apply(package, edits)


def test_failure_in_second_file_leaves_all_baseline_bytes_intact(package):
    before = [(item.path, item.content) for item in package.files]
    with pytest.raises(SkillPatchError):
        apply(package, [patch(), patch('references/example.md', original='不存在的文字')])
    assert [(item.path, item.content) for item in package.files] == before


def test_candidate_generator_uses_model_reply_and_bounded_context(package):
    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        return json.dumps({'patches': [patch(), patch('references/example.md')]}, ensure_ascii=False)

    result = asyncio.run(draft_package(runner, package, {'explicit_user_change': '按主题分点'},
                                     editable_paths=('SKILL.md', 'references/example.md')))
    assert result.digest != package.digest
    assert len(prompts) == 1
    assert '独立的经验 Agent' in prompts[0]
    assert 'references/example.md' in prompts[0]
    assert 'name: reader' not in prompts[0]

    class NoBudget:
        def fits(self, prompt):
            return False

    with pytest.raises(ContextLimit):
        asyncio.run(draft_package(runner, package, {}, editable_paths=('SKILL.md',), budget=NoBudget()))
    assert len(prompts) == 1


def test_insufficient_evidence_is_not_a_successful_candidate(package):
    async def runner(prompt):
        return 'null'

    with pytest.raises(SkillEvidenceInsufficient):
        asyncio.run(draft_package(runner, package, {}, editable_paths=('SKILL.md',)))


@pytest.mark.parametrize('raw', ['{}', '{"patches":[]}', '{"patches":[{"path":"SKILL.md"}]}'])
def test_invalid_model_payload_is_repairable_without_echoing_content(package, raw):
    with pytest.raises(SkillPatchError, match='包候选格式无效'):
        apply_package_patch(package, raw, editable_paths=('SKILL.md',))


def test_unchanged_files_retain_exact_original_bytes(package):
    candidate = apply(package, [patch()])
    assert candidate.files[1] is package.files[1]
    assert candidate.files[2] is package.files[2]


def test_candidate_file_and_package_limits_are_enforced(package, monkeypatch):
    from personal_ai.agents import skill_package
    monkeypatch.setattr(skill_package, 'MAX_FILE_BYTES', 1)
    with pytest.raises(SkillPatchError, match='文件超过'):
        apply(package, [patch()])
    monkeypatch.setattr(skill_package, 'MAX_FILE_BYTES', 1024 * 1024)
    monkeypatch.setattr(skill_package, 'MAX_PACKAGE_BYTES', 1)
    with pytest.raises(SkillPatchError, match='包超过'):
        apply(package, [patch()])


def test_patches_cannot_depend_on_an_earlier_patch_output(package):
    with pytest.raises(SkillPatchError, match='精确匹配'):
        apply(package, [patch(), patch(original='按主题分点。', replacement='按主题写小标题。')])


def test_reference_front_matter_is_preserved_and_cannot_be_patched():
    package = SkillPackage((
        PackageFile('SKILL.md', b'# Reader\n'),
        PackageFile('references/example.md', '---\nname: example\n---\n# 示例\n写成长段。\n'.encode()),
    ))
    candidate = apply(package, [patch('references/example.md')])
    assert candidate.files[1].content.startswith(b'---\nname: example\n---\n')
    with pytest.raises(SkillPatchError, match='精确匹配'):
        apply(package, [patch('references/example.md', original='name: example', replacement='name: changed')])


def test_package_review_includes_unchanged_resources_and_identifies_binary_limits(package):
    from personal_ai.agents.skill_package import review_package
    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        return '{"verdict":"pass","findings":[],"validation_cases":[]}'

    candidate = apply(package, [patch()])
    result = asyncio.run(review_package(runner, package, candidate, feedback='分点。', rules='对应源码。',
                                       validation_plan={'validation_cases': []}))
    payload = json.loads(prompts[0].split('\n', 1)[1])
    assert result['verdict'] == 'pass'
    files = {item['path']: item for item in payload['candidate']['files']}
    assert files['references/example.md']['text'] == '# 示例\n写成长段。\n'
    assert 'name: reader' in files['SKILL.md']['text']
    assert 'text' not in files['image.png']
    assert '二进制' in files['image.png']['content_review']
    assert payload['candidate']['digest'] == candidate.digest


@pytest.mark.parametrize('reply', [
    '{"verdict":"pass","findings":["存在冲突"],"validation_cases":[]}',
    '{"verdict":"pass","findings":[],"validation_cases":[{"name":"替换标准","condition":"新要求","delivery":"正式稿"}]}',
    '{"verdict":"revise","findings":[],"validation_cases":[]}',
])
def test_package_review_rejects_invalid_verdict_or_new_plan(package, reply):
    from personal_ai.agents.skill_package import review_package
    from personal_ai.agents.experience import SkillReviewFormatError

    async def runner(prompt):
        return reply

    with pytest.raises(SkillReviewFormatError):
        asyncio.run(review_package(runner, package, apply(package, [patch()]), feedback='分点。',
                                   rules='对应源码。', validation_plan={'validation_cases': []}))


def test_full_package_review_stops_before_dispatch_when_context_is_insufficient(package):
    from personal_ai.agents.skill_package import review_package

    async def forbidden(prompt):
        raise AssertionError('超限不应派发')

    class NoBudget:
        def fits(self, prompt):
            return False

    with pytest.raises(ContextLimit):
        asyncio.run(review_package(forbidden, package, apply(package, [patch()]), feedback='分点。',
                                   rules='对应源码。', validation_plan={'validation_cases': []}, budget=NoBudget()))


def test_package_no_change_is_explicit_not_a_patch(package):
    from personal_ai.agents.skill_package import draft_package
    from personal_ai.agents.experience import SkillEvidenceInsufficient
    async def runner(prompt):
        assert 'covered_by_baseline' in prompt
        return '{"no_change":"covered_by_baseline"}'
    with pytest.raises(SkillEvidenceInsufficient) as failure:
        asyncio.run(draft_package(runner, package, {}, editable_paths=['SKILL.md'], report_no_change=True))
    assert failure.value.reason == 'covered_by_baseline'


@pytest.mark.parametrize('defect', ['none', 'missing', 'partial', 'clarify', 'duplicate', 'unknown', 'blank', 'mechanical', 'revise'])
def test_package_semantic_exemption_requires_named_independent_reason(package, defect):
    from personal_ai.agents.skill_package import review_package
    from personal_ai.agents.experience import SkillReviewFormatError
    requirement = {'name': '自然表达', 'condition': '表达自然', 'delivery': '正式稿'}
    evidence = [{'name': '自然表达', 'reason': '需结合全文判断语气，无明确布局或固定字句。'}]
    requirements = [requirement]
    if defect in {'missing', 'clarify'}:
        evidence = []
    elif defect == 'partial':
        requirements.append({'name': '衔接自然', 'condition': '行文连贯', 'delivery': '正式稿'})
    elif defect == 'duplicate':
        evidence *= 2
    elif defect == 'unknown':
        evidence[0]['name'] = '另一个要求'
    elif defect == 'blank':
        evidence[0]['reason'] = ' '
    elif defect == 'mechanical':
        requirement['text_checks'] = [{'mode': 'contains', 'text': '摘要'}]

    async def runner(prompt):
        return json.dumps({'verdict': defect if defect in {'revise', 'clarify'} else 'pass',
                           'findings': ['需要修改或澄清'] if defect in {'revise', 'clarify'} else [],
                           'validation_cases': [], 'semantic_only_cases': evidence})

    async def run():
        return await review_package(runner, package, apply(package, [patch()]), feedback='表达自然', rules='对应源码',
                                    validation_plan={'validation_cases': requirements})

    if defect in {'none', 'clarify'}:
        result = asyncio.run(run())
        assert result.get('semantic_only_cases', []) == evidence
    else:
        with pytest.raises(SkillReviewFormatError):
            asyncio.run(run())


@pytest.mark.parametrize('version', [2, 3])
@pytest.mark.parametrize('has_fragment', [True, False])
def test_package_review_checks_remaining_format_requirements_in_mixed_plans(package, version, has_fragment):
    from personal_ai.agents.skill_package import review_package

    case = {'name': '单项状态', 'condition': '仅交付一行，以「状态：」开头', 'delivery': '正式稿'}
    if has_fragment:
        case['text_checks'] = [{'mode': 'contains', 'text': '状态：'}]

    async def runner(prompt):
        assert ('包括已经填写部分机械断言的场景' in prompt) is (version >= 3)
        assert ('所在行、顺序或精确行数' in prompt) is (version >= 3)
        assert ('condition 漏掉明确要求，返回 clarify' in prompt) is (version >= 3)
        assert ('pass 必须覆盖所有无机械断言的原要求' in prompt) is not has_fragment
        return json.dumps({'verdict': 'clarify', 'findings': ['计划遗漏固定行数或字面检查'], 'validation_cases': []})

    result = asyncio.run(review_package(runner, package, apply(package, [patch()]), feedback=case['condition'],
                                       rules='核对当前材料', validation_plan={'validation_cases': [case]},
                                       prompt_version=version))
    assert result['verdict'] == 'clarify'
