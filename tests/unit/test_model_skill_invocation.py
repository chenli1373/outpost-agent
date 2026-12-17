import asyncio
from pathlib import Path
import subprocess

import pytest

from personal_ai.domain.calls import ToolCall
from personal_ai.policy import PermissionBroker, PolicyReview
from personal_ai.skills.model_invocation import SKILL_TOOL, SkillInvocation
from personal_ai.skills.path_scope import matches_skill_path, skill_path_patterns


@pytest.mark.parametrize(('file', 'pattern', 'expected'), [
    ('reports/index.md', 'reports/**/*.md', True),
    ('reports/2026/index.md', 'reports/*.md', False),
    ('reports/index.md', '*.md', True),
    ('reports/index.md', '/*.md', False),
    ('index.md', '/*.md', True),
    ('src/nested/app.tsx', 'src/**/*.{ts,tsx}, test/*.md', True),
    ('src/api/app.md', 'src/**/*.{ts,tsx}, test/*.md', False),
    ('photos [2024/index.md', 'photos [2024/**', False),
    ('photos [2024/index.md', r'photos \[2024/**', True),
    ('test/a.md', ['test/[ab].md'], True),
    ('test/n.md', 'test/[^x].md', True),
    ('test/x.md', 'test/[^x].md', False),
    ('test/^.md', 'test/[^x].md', True),
    ('test/n.md', 'test/[!x].md', True),
    ('test/^.md', 'test/[x^].md', True),
    ('test/^.md', 'test/[^].md', False),
    ('test/].md', 'test/[]a].md', True),
    ('test/a.md', 'test/[]a].md', True),
    ('test/b.md', 'test/[]a].md', False),
    ('test/].md', 'test/[^]].md', False),
    ('test/a.md', 'test/[^]].md', True),
    ('test/,.md', 'test/[],a].md, docs/*.md', True),
    ('test/a.md', 'test/[a,b].md, docs/*.md', True),
    ('test/,.md', 'test/[a,b].md, docs/*.md', True),
    ('test/b.md', 'test/{[a,b],c}.md', True),
    ('test/c.md', 'test/{[a,b],c}.md', True),
    ('test/,.md', 'test/{[a,b],c}.md', True),
    ('test/c.md', 'test/{[a,b]}.md', False),
    ('test/{a}.md', 'test/[{}][a,b][{}].md', True),
    ('docs/second.md', 'missing[pattern, docs/*.md', True),
    ('test/a,b.md', r'test/{a\,b,c}.md', True),
])
def test_skill_paths_match_project_relative_files(file, pattern, expected):
    assert matches_skill_path(Path(file), skill_path_patterns(pattern)) is expected


def test_skill_path_visibility_uses_successful_file_results_and_frozen_replay_paths(tmp_path):
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.runtime import RuntimeStore

    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    project = tmp_path / 'source'
    replay_file = tmp_path / 'workspace' / 'material.txt'
    task, session = runtime.create_submission('核对材料', '核对材料', system_messages=lambda _: ())
    catalog = {'reports': {'paths': ['reports/**/*.md'], 'version': 'v1', 'description': '报告'}}
    gateway = SkillInvocation(None, {'model_selection': None}, session, catalog, None, runtime=runtime,
                              project_root=project, replay_paths={replay_file: project / 'reports' / 'index.md'})
    assert gateway.refresh_catalog() is None
    assert gateway.path_activations(project / 'reports' / 'index.md') == ()
    matched = gateway.path_activations(replay_file)
    assert matched == ('reports',)
    failed = runtime.record_tool_call(task, session, ToolCall('failed', 'read'), status='dispatched')
    runtime.finish_tool_call(failed, status='failed', project_file=replay_file, skill_activations=matched)
    assert gateway.refresh_catalog() is None
    read = runtime.record_tool_call(task, session, ToolCall('read', 'read'), status='dispatched')
    runtime.finish_tool_call(read, status='ok', project_file=replay_file, skill_activations=matched)
    assert not gateway.offers('reports')
    early_load = ToolCall('early-load', 'skill', {'name': 'reports'})
    assert asyncio.run(gateway.execute(early_load, SKILL_TOOL)).status == 'denied'
    assert 'reports：报告' in gateway.refresh_catalog()
    assert gateway.offers('reports')


@pytest.mark.parametrize('same_timestamp', [False, True])
def test_skill_path_activation_survives_reopen_and_branches_at_the_selected_reply(tmp_path, monkeypatch, same_timestamp):
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.runtime import RuntimeStore

    if same_timestamp:
        monkeypatch.setattr('personal_ai.persistence.repositories.runtime._now',
                            lambda: '2026-12-05T00:00:00+00:00')
    database = tmp_path / 'state.sqlite3'
    runtime = RuntimeStore(Store(database))
    catalog = {'reports': {'paths': ['reports/**/*.md'], 'version': 'v1', 'description': '报告'}}
    task, session = runtime.create_submission('核对材料', '核对材料', system_messages=lambda _: (),
                                             skill_catalog=catalog, skill_project_root=str(tmp_path), project_key=str(tmp_path))
    early = runtime.complete_reply(task, session, '先前回复', turn_detail={})
    read = runtime.record_tool_call(task, session, ToolCall('read', 'read'), status='dispatched')
    runtime.finish_tool_call(read, status='ok', project_file=tmp_path / 'reports' / 'index.md',
                             skill_activations=('reports',), content='{"status":"ok"}')
    late = runtime.complete_reply(task, session, '读后回复', turn_detail={})
    runtime = RuntimeStore(Store(database))
    assert runtime.activated_skill_names(session) == {'reports'}
    for reply, expected in ((early, set()), (late, {'reports'})):
        branch, branch_session, _ = runtime.fork_interactive(
            task, reply['id'], model_call_limit=None, tool_call_limit=None, tool_proposal_limit=None,
            context_chars_limit=None,
        )
        assert runtime.activated_skill_names(branch_session) == expected
        assert runtime.seen_skill_directories(branch, str(tmp_path)) == sorted(expected)
        first_copy = runtime.artifacts(branch)[0]
        earlier_task, earlier_branch, _ = runtime.fork_interactive(
            branch, first_copy['id'], model_call_limit=None, tool_call_limit=None, tool_proposal_limit=None,
            context_chars_limit=None,
        )
        assert runtime.activated_skill_names(earlier_branch) == set()
        assert runtime.seen_skill_directories(earlier_task, str(tmp_path)) == []


def test_model_skill_permission_is_scoped_to_the_frozen_catalog():
    policy = PolicyReview(skill_load_names=frozenset({'reader'}))
    known = ToolCall('known', 'skill', {'name': 'reader'})
    unknown = ToolCall('unknown', 'skill', {'name': 'other'})
    permission = PermissionBroker()
    assert permission.review(known, SKILL_TOOL).allowed
    assert policy.review(known, SKILL_TOOL).allowed
    assert policy.review(unknown, SKILL_TOOL).reason == 'skill_not_in_frozen_catalog'
    permission.revoke()
    assert not permission.review(known, SKILL_TOOL).allowed
    assert permission.capabilities == frozenset()


def test_model_skill_listing_drops_lower_priority_descriptions_when_escaped_budget_overflows():
    gateway = SkillInvocation(None, {'model_selection': {'context_window': 8000}}, 2, {
        'frequent': {'version': 'v0', 'description': '常用流程'},
        'long': {'version': 'v1', 'description': '<' * 21},
        'reader': {'version': 'v2', 'description': '核对资料'},
    }, None)

    assert gateway.binding().description.splitlines()[-3:] == ['frequent：常用流程', 'long', 'reader']


def test_model_skill_listing_preserves_word_boundaries_in_multiline_descriptions():
    gateway = SkillInvocation(None, {'model_selection': None}, 2, {
        'reader': {'version': 'v1', 'description': 'Review source\nfiles\tfor <project>\x1b\u202e'},
    }, None)

    assert gateway.binding().description.splitlines()[-1] == 'reader：Review source files for &lt;project&gt;'


def test_model_skill_aliases_share_only_identical_descriptions_of_the_same_version():
    summary = '甲' * 30
    scoped_summary = '适用目录 子目录。'
    gateway = SkillInvocation(None, {'model_selection': {'context_window': 6900}}, 2, {
        'reader': {'version': 'v1', 'description': summary},
        'reader-alias': {'version': 'v1', 'description': summary},
        'nested:reader': {'version': 'v1', 'description': scoped_summary},
        'reviewer': {'version': 'v2', 'description': summary},
    }, None)

    assert gateway.binding().description.splitlines()[-4:] == [
        f'reader：{summary}', 'reader-alias', f'nested:reader：{scoped_summary}', f'reviewer：{summary}',
    ]


def test_model_skill_load_returns_frozen_identity_with_rendered_body():
    async def resolve(task, version):
        assert task['id'] == 1 and version == 'v1'
        return {'digest': 'snapshot', 'markdown': '整理 $0（${CLAUDE_SESSION_ID}）', 'metadata': {}}

    gateway = SkillInvocation(resolve, {'id': 1, 'model_selection': None}, 2, {
        'reader': {'version': 'v1', 'description': '说明\x1b<项目>'},
    }, None)
    binding = gateway.binding()
    assert '说明&lt;项目&gt;' in binding.description
    assert '整理' not in binding.description
    result = asyncio.run(gateway.execute(
        ToolCall('known', 'skill', {'name': 'reader', 'arguments': '合成记录'}), binding,
    ))
    assert result.status == 'ok'
    assert result.summary.endswith('整理 合成记录（2）')
    assert result.data['version'] == 'v1' and result.data['digest'] == 'snapshot'
    assert result.data['offset'] == 0 and len(result.data['invocation_digest']) == 64


def test_model_skill_load_suppresses_appended_arguments_when_named_placeholder_is_missing():
    async def resolve(task, version):
        return {'digest': 'snapshot', 'markdown': '分支 [$branch]', 'metadata': {'arguments': ['issue', 'branch']}}

    gateway = SkillInvocation(resolve, {'id': 1, 'model_selection': None}, 2, {
        'reader': {'version': 'v1', 'description': '说明'},
    }, None)
    result = asyncio.run(gateway.execute(ToolCall('load', 'skill', {
        'name': 'reader', 'arguments': '议题甲',
    }), SKILL_TOOL))
    assert result.status == 'ok'
    assert result.summary.endswith('分支 []')


@pytest.mark.parametrize(('page', 'spare_byte'), [('🙂', 0), ('a' * 9, 1)])
def test_model_skill_tight_page_budgets_the_actual_continuation_offset(page, spare_byte):
    header = '已加载项目 Skill reader（固定版本 v1）。\n'
    footer = f'\n[Skill 正文未读完。继续使用相同名称和参数，设置 offset={len(page)}。]'
    expected = header + page + footer
    budget = len(expected.encode()) + spare_byte

    async def resolve(task, version):
        return {'digest': 'snapshot', 'markdown': page + 'a' * 1000, 'metadata': {}}

    def load(page_budget):
        selection = {'context_window': 2048 + 512 + (page_budget * 4 + 2) // 3, 'max_output_tokens': 512}
        gateway = SkillInvocation(resolve, {'model_selection': selection}, 2, {
            'reader': {'version': 'v1', 'description': '说明'},
        }, None)
        return asyncio.run(gateway.execute(ToolCall('load', 'skill', {'name': 'reader'}), SKILL_TOOL))

    result = load(budget)
    assert result.status == 'ok' and result.summary == expected
    if len(page) == 1:
        assert load(budget - 1).status == 'failed'


def test_model_skill_returns_exactly_fitting_final_page_without_another_offset(tmp_path):
    import json
    import re

    from personal_ai.domain.session import Message
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.runtime import RuntimeStore

    header = '已加载项目 Skill reader（固定版本 v1）。\n'
    room = 32_768 - len(header.encode())
    footer = '\n[Skill 正文未读完。继续使用相同名称和参数，设置 offset=00000。]'
    first_body = 'a' * (room - len(footer.encode()))
    final_body = '🙂' + 'b' * (room - len('🙂'.encode()))
    markdown = first_body + final_body

    async def resolve(task, version):
        return {'digest': 'snapshot', 'markdown': markdown, 'metadata': {}}

    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite'))
    task = runtime.create_task('读取完整末页')
    session = runtime.create_session(task)
    gateway = SkillInvocation(resolve, runtime.task(task), session, {
        'reader': {'version': 'v1', 'description': '说明'},
    }, None, runtime=runtime)
    first = asyncio.run(gateway.execute(ToolCall('first', 'skill', {'name': 'reader'}), SKILL_TOOL))
    offset = int(re.search(r'offset=(\d+)', first.summary)[1])
    assert offset == len(first_body)
    runtime.append_message(session, Message('tool', json.dumps({'status': 'ok', 'skill': first.data}), 'skill', 'first'))

    final = asyncio.run(gateway.execute(ToolCall('final', 'skill', {'name': 'reader', 'offset': offset}), SKILL_TOOL))

    assert final.status == 'ok'
    assert len(final.summary.encode()) == 32_768
    assert final.summary == header + final_body
    assert final.data['invocation_digest'] == first.data['invocation_digest']


def test_model_skill_paginates_without_losing_multibyte_text_or_rendered_arguments(tmp_path):
    import json
    import re

    from personal_ai.domain.session import Message
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.runtime import RuntimeStore

    markdown = '流程：$0（${CLAUDE_SESSION_ID}）\n' + '中🙂' * 6400 + '末尾验收'

    async def resolve(task, version):
        return {'digest': 'snapshot', 'markdown': markdown, 'metadata': {}}

    store = Store(tmp_path / 'state.sqlite')
    runtime = RuntimeStore(store)
    task = runtime.create_task('测试分页')
    session = runtime.create_session(task)
    catalog = {
        'reader': {'version': 'v1', 'description': '说明'},
        'reader-alias': {'version': 'v1', 'description': '说明'},
        'other-reader': {'version': 'v2', 'description': '说明'},
    }
    gateway = SkillInvocation(resolve, runtime.task(task), session, catalog, None, runtime=runtime)

    def load(offset, arguments='合成记录', name='reader'):
        return asyncio.run(gateway.execute(ToolCall(str(offset), 'skill', {
            'name': name, 'arguments': arguments, 'offset': offset,
        }), SKILL_TOOL))

    first = load(0)
    assert first.status == 'ok' and len(first.summary.encode()) <= 32_768
    chunk, continuation = first.summary.split('\n', 1)[1].rsplit('\n', 1)
    offset = int(re.search(r'offset=(\d+)', continuation)[1])
    assert offset == len(chunk)
    assert load(offset).status == 'failed'
    runtime.append_message(session, Message('tool', json.dumps({'status': 'ok', 'skill': first.data}), 'skill', '0'))
    gateway = SkillInvocation(resolve, runtime.task(task), session, catalog, None, runtime=RuntimeStore(store))
    assert load(offset, '另一组参数', name='reader-alias').status == 'failed'
    assert load(offset, name='other-reader').status == 'failed'
    second = load(offset, name='reader-alias')
    assert second.status == 'ok'
    expected = markdown.replace('$0', '合成记录').replace('${CLAUDE_SESSION_ID}', str(session))
    assert chunk + second.summary.split('\n', 1)[1] == expected
    assert first.data['invocation_digest'] == second.data['invocation_digest']
    assert (first.data['offset'], second.data['offset']) == (0, offset)
    assert load(-1).status == load(50_000).status == 'failed'

    reply = runtime.complete_reply(task, session, '先保留首页', turn_detail={})
    branch, branch_session, _ = runtime.fork_interactive(
        task, reply['id'], model_call_limit=None, tool_call_limit=None,
        tool_proposal_limit=None, context_chars_limit=None,
    )
    gateway = SkillInvocation(resolve, runtime.task(branch), branch_session, catalog, None, runtime=RuntimeStore(store))
    assert load(offset, '另一组参数').status == 'failed'
    continued = load(offset)
    assert continued.status == 'ok'
    assert continued.data['invocation_digest'] == first.data['invocation_digest']
    assert chunk + continued.summary.split('\n', 1)[1] == expected
    assert f'流程：合成记录（{branch_session}）' in load(0).summary
    branch_reply = runtime.complete_reply(branch, branch_session, '继承首页', turn_detail={})
    nested, nested_session, _ = runtime.fork_interactive(
        branch, branch_reply['id'], model_call_limit=None, tool_call_limit=None,
        tool_proposal_limit=None, context_chars_limit=None,
    )
    gateway = SkillInvocation(resolve, runtime.task(nested), nested_session, catalog, None, runtime=RuntimeStore(store))
    assert load(offset).data['invocation_digest'] == first.data['invocation_digest']


def test_model_skill_continues_saved_page_rendered_before_named_argument_alignment(tmp_path):
    import json
    from hashlib import sha256

    from personal_ai.domain.session import Message
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.runtime import RuntimeStore

    async def resolve(task, version):
        return {'digest': 'snapshot', 'markdown': '分支 [$branch]', 'metadata': {'arguments': ['issue', 'branch']}}

    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite'))
    task = runtime.create_task('继续原正文')
    session = runtime.create_session(task)
    legacy = '分支 []\n\nARGUMENTS: 议题甲'
    digest = sha256(legacy.encode()).hexdigest()
    first_page = {'status': 'ok', 'skill': {'version': 'v1', 'offset': 0, 'invocation_digest': digest}}
    runtime.append_message(session, Message('tool', json.dumps(first_page), 'skill', 'page-0'))
    current_page = {'status': 'ok', 'skill': first_page['skill'] | {
        'invocation_digest': sha256('分支 []'.encode()).hexdigest(),
    }}
    runtime.append_message(session, Message('tool', json.dumps(current_page), 'skill', 'new-page-0'))
    gateway = SkillInvocation(resolve, runtime.task(task), session, {'reader': {'version': 'v1'}}, None, runtime=runtime)
    continued = asyncio.run(gateway.execute(ToolCall('page-1', 'skill', {
        'name': 'reader', 'arguments': '议题甲', 'offset': len('分支 []\n\n'),
    }), SKILL_TOOL))
    assert continued.status == 'ok' and continued.summary.endswith('ARGUMENTS: 议题甲')
    assert continued.data['invocation_digest'] == digest


def test_model_skill_resource_requires_current_session_load_and_intact_binding(tmp_path):
    import json
    from hashlib import sha256

    from personal_ai.domain.session import Message
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.runtime import RuntimeStore
    from personal_ai.skills.library import SkillLibrary

    source = tmp_path / 'reader'
    source.mkdir()
    entry = source / 'SKILL.md'
    entry.write_text('读取 ${CLAUDE_SKILL_DIR}/notes.md。\n')
    (source / 'notes.md').write_text('本包资源\n')
    store = Store(tmp_path / 'state.sqlite')
    library = SkillLibrary(store)
    item = library.install_local(source)
    project = '测试项目'
    library.bind(project, item['version'])
    runtime = RuntimeStore(store)
    task = runtime.create_task('读取项目 Skill', project_key=project)
    session = runtime.create_session(task)

    async def resolve(task, version):
        return library.model_document(sha256(project.encode()).hexdigest(), version)

    gateway = SkillInvocation(resolve, runtime.task(task), session, library.model_catalog(project), None, runtime=runtime)
    resource = library.runtime_resources(item['version'])['root'] / 'notes.md'
    assert not asyncio.run(gateway.resource_read_allowed(resource))
    result = asyncio.run(gateway.execute(ToolCall('load-1', 'skill', {'name': 'reader'}), SKILL_TOOL))
    assert str(resource) in result.summary
    runtime.append_message(session, Message('tool', json.dumps({'status': 'ok', 'data': result.data}), 'skill', 'load-1'))
    assert asyncio.run(gateway.resource_read_allowed(resource))
    assert not asyncio.run(gateway.resource_read_allowed(resource.parent / 'unlisted.md'))
    assert not asyncio.run(gateway.resource_read_allowed(resource.parent / '..' / item['digest'] / resource.name))
    other = SkillInvocation(resolve, runtime.task(task), runtime.create_session(task), gateway.catalog, None, runtime=runtime)
    assert not asyncio.run(other.resource_read_allowed(resource))
    library.unbind(project, item['version'])
    assert not asyncio.run(gateway.resource_read_allowed(resource))
    library.bind(project, item['version'])
    resource.chmod(0o600)
    resource.write_text('改变了冻结文件\n')
    assert not asyncio.run(gateway.resource_read_allowed(resource))


def test_model_skill_frozen_catalog_requires_current_binding_after_version_change(tmp_path):
    import json
    import re

    from personal_ai.domain.session import Message
    from personal_ai.persistence.repositories.runtime import RuntimeStore
    from hashlib import sha256

    from personal_ai.persistence.database import Store
    from personal_ai.skills.library import SkillLibrary

    source = tmp_path / 'reader'
    source.mkdir()
    entry = source / 'SKILL.md'
    entry.write_text('原版规则\n' + '原版正文' * 4000 + '原版末页')
    library = SkillLibrary(Store(tmp_path / 'state.sqlite'))
    old = library.install_local(source)['version']
    project = '测试项目'
    library.bind(project, old)
    catalog = library.model_catalog(project)

    async def resolve(task, version):
        return library.model_document(sha256(project.encode()).hexdigest(), version)

    runtime = RuntimeStore(library.store)
    task = runtime.create_task('测试续页时的绑定')
    session = runtime.create_session(task)
    gateway = SkillInvocation(resolve, runtime.task(task), session, catalog, None, runtime=runtime)

    def load(offset=0):
        return asyncio.run(gateway.execute(ToolCall(str(offset), 'skill', {
            'name': 'reader', 'offset': offset,
        }), SKILL_TOOL))

    first = load()
    assert first.status == 'ok' and '原版规则' in first.summary
    runtime.append_message(session, Message('tool', json.dumps({'status': 'ok', 'data': first.data}), 'skill', '0'))
    offset = int(re.search(r'offset=(\d+)', first.summary)[1])
    assert load(offset).summary.endswith('原版末页')
    entry.write_text('新版规则\n')
    new = library.install_local(source)['version']
    library.bind(project, new, expected_version=old)
    assert library.model_catalog(project)['reader']['version'] == new
    assert load().status == load(offset).status == 'failed'
    library.rollback_binding(project, old, expected_version=new)
    assert load().summary == first.summary
    assert load(offset).summary.endswith('原版末页')
    library.unbind(project, old)
    assert load().status == load(offset).status == 'failed'


def test_model_catalog_uses_scoped_name_for_bound_nested_skill(tmp_path):
    from hashlib import sha256
    import os

    from personal_ai.persistence.database import Store
    from personal_ai.skills.library import SkillLibrary

    repository = tmp_path / 'repo'
    subprocess.run(['git', 'init', '-q', str(repository)], check=True)
    root = repository / '.claude' / 'skills' / 'reader'
    nested = repository / 'apps' / 'web' / '.claude' / 'skills' / 'reader'
    library = SkillLibrary(Store(tmp_path / 'state.sqlite'))
    for source in (root, nested):
        source.mkdir(parents=True)
        (source / 'SKILL.md').write_text('---\nname: reader\ndescription: 核对资料\n---\n# 正文\n')
    root_version = library.install_local(root)['version']
    storage_alias = 'project-' + sha256(os.fsencode(nested)).hexdigest()
    nested_version = library.install_local(nested, alias=storage_alias)['version']
    project = str(repository)
    library.bind(project, root_version)
    assert library.model_catalog(project).keys() == {'reader'}
    library.bind(project, nested_version)

    catalog = library.model_catalog(project)
    assert {name: item['version'] for name, item in catalog.items()} == {
        'reader': root_version, 'apps/web:reader': nested_version,
    }
    assert catalog['apps/web:reader']['description'] == '适用目录 apps/web。核对资料'
    assert {item['alias'] for item in library.bindings(project)} == {'reader', storage_alias}
    library.bind('其他项目', nested_version)
    assert library.model_catalog('其他项目').keys() == {storage_alias}


def test_model_catalog_resolves_bound_personal_names_before_project_names(tmp_path, monkeypatch):
    from hashlib import sha256
    import os

    from personal_ai.persistence.database import Store
    from personal_ai.skills.library import SkillLibrary

    monkeypatch.setattr('pathlib.Path.home', classmethod(lambda cls: tmp_path / 'home'))
    library = SkillLibrary(Store(tmp_path / 'state.sqlite'))
    project = tmp_path / 'repo'
    project_source = project / '.claude' / 'skills' / 'project-reader'
    personal_root = tmp_path / 'home' / '.personal-ai' / 'skills'

    def install(source, *, alias=None):
        source.mkdir(parents=True)
        (source / 'SKILL.md').write_text('---\nname: reader\n---\n# 正文\n')
        return library.install_local(source, alias=alias)['version']

    local = install(project_source)
    library.bind(str(project), local)
    assert library.model_catalog(str(project)).keys() == {'reader'}

    personal = {}
    for folder in ('north-reader', 'south-reader'):
        source = personal_root / folder
        storage_alias = 'personal-' + sha256(os.fsencode(source)).hexdigest()
        personal[folder] = install(source, alias=storage_alias)
        assert personal[folder] not in {entry['version'] for entry in library.model_catalog(str(project)).values()}
        library.bind(str(project), personal[folder])
        catalog = library.model_catalog(str(project))
        if folder == 'north-reader':
            assert {name: item['version'] for name, item in catalog.items()} == {
                'reader': personal[folder], 'project-reader': local,
            }
        else:
            assert {name: item['version'] for name, item in catalog.items()} == {'project-reader': local, **personal}


@pytest.mark.parametrize('conflict', ['single-alternate', 'directory-owner', 'no-directory-owner'])
def test_model_catalog_resolves_a_contested_personal_directory_alias(tmp_path, monkeypatch, conflict):
    from personal_ai.persistence.database import Store
    from personal_ai.skills.library import SkillLibrary

    monkeypatch.setattr('pathlib.Path.home', classmethod(lambda cls: tmp_path / 'home'))
    library = SkillLibrary(Store(tmp_path / 'state.sqlite'))
    project = tmp_path / 'repo'
    personal_source = tmp_path / 'home' / '.personal-ai' / 'skills' / 'reader'
    project_source = project / '.claude' / 'skills' / 'project-reader'

    def install(source, name, *, alias=None):
        source.mkdir(parents=True)
        (source / 'SKILL.md').write_text(f'---\nname: {name}\n---\n# 正文\n')
        return library.install_local(source, alias=alias)['version']

    if conflict == 'no-directory-owner':
        personal_source = personal_source.with_name('personal-reader')
        personal = install(personal_source, 'reader', alias=personal_source.name)
    else:
        personal = install(personal_source, 'personal-reader')
    local = install(project_source, 'reader')
    library.bind(str(project), local)
    assert library.model_catalog(str(project)).keys() == {'reader'}
    library.bind(str(project), personal)

    expected = {'personal-reader': personal, 'project-reader': local}
    if conflict != 'no-directory-owner':
        expected['reader'] = personal
    if conflict != 'single-alternate':
        staging = install(personal_source.with_name('staging-reader'), 'reader', alias='staging-reader')
        library.bind(str(project), staging)
        expected['staging-reader'] = staging

    assert {name: item['version'] for name, item in library.model_catalog(str(project)).items()} == expected


def test_review_recovers_complete_skill_pages_and_rejects_tampered_body():
    import json
    from hashlib import sha256

    from personal_ai.persistence.database import StateConflict
    from personal_ai.skills.model_invocation import frozen_skill_invocations

    first, last = '规则：引用原文🙂', '\n仅交付核验结果。'
    identity = {'version': 'v1', 'digest': 'fixed-package'}
    invocation = sha256((first + last).encode()).hexdigest()

    def page(offset, text):
        return json.dumps({'status': 'ok', 'summary': '已加载项目 Skill 核查。\n' + text,
                           'skill': identity | {'invocation_digest': invocation, 'offset': offset}})

    beginning = page(0, first + f'\n[Skill 正文未读完。继续使用相同名称和参数，设置 offset={len(first)}。]')
    ending = page(len(first), last)
    assert frozen_skill_invocations([beginning, beginning, ending], [identity]) == f'Skill 版本 v1\n{first}{last}'
    with pytest.raises(StateConflict, match='不完整'):
        frozen_skill_invocations([beginning], [identity])
    with pytest.raises(StateConflict, match='摘要不匹配'):
        frozen_skill_invocations([beginning, page(len(first), '被改写')], [identity])


def test_frozen_catalog_only_rebuilds_on_activation(tmp_path):
    from unittest.mock import Mock
    runtime = Mock()
    runtime.store.path = tmp_path / 'test.db'
    runtime.activated_skill_names.side_effect = [set(), {'reports'}]
    catalog = {'a': {'description': '整理', 'version': 'v1'},
               'reports': {'description': '报告', 'version': 'v2', 'paths': ['*.md']}}
    gateway = SkillInvocation(None, {'model_selection': None}, 1, catalog, None, runtime=runtime)
    first = gateway.binding()
    assert gateway.refresh_catalog() == first.description and '报告' not in first.description
    assert gateway.binding() is first
    assert '报告' in gateway.refresh_catalog()
    second = gateway.binding()
    assert second is not first
    assert all(gateway.refresh_catalog() == second.description for _ in range(10))
    assert runtime.activated_skill_names.call_count == 2
