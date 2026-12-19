"""真实启动配置的工程测试：不使用旧工作流自动播种夹具，不调用真实模型。"""

from hashlib import sha256
from pathlib import Path
import subprocess

import pytest
from fastapi.testclient import TestClient

from personal_ai.adapters.pi.runner import PiRunner
from personal_ai.interfaces.http.api import create_app
from personal_ai.personalization.memory import Memory
from personal_ai.persistence.database import StateConflict, Store
from personal_ai.persistence.repositories.runtime import RuntimeStore
from personal_ai.skills.library import SkillLibrary
from personal_ai.skills.registry import BASELINE, WEEKLY, SkillVersions, initialize_version_tables


AUTH = {'Authorization': 'Bearer test-token'}


def test_fresh_service_only_registers_product_skills_and_allows_plain_tasks(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    (inbox / 'sample.md').write_text('合成材料，不应触发旧个人流程')
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=workspace)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner, skill_install_root=tmp_path / 'skills'), headers=AUTH) as client:
        identities = client.get('/skill-identities').raise_for_status().json()['items']
        assert len(identities) == 2
        assert all(item['category'] == 'builtin' for item in identities)
        library = client.get('/skill-library').json()['items']
        assert {item['alias'] for item in library} == {'skill-installer', 'find-skills'}
        assert client.get('/skills').json()['active'] is None
        assert client.get('/skills').json()['selected'] is None
        assert client.get('/skills').json()['items'] == []
        choices = client.get('/runtime/skills').json()
        assert {item['alias'] for item in choices} == {'skill-installer', 'find-skills'}
        assert all(item['scope'] == 'installed' for item in choices)
        expected = {item['alias']: item['metadata']['description'] for item in library}
        assert {item['alias']: item['description'] for item in choices} == expected
        assert client.post('/inbox/scan').status_code == 409
        rejected = client.post('/runtime/tasks', json={
            'prompt': '合成任务', 'skill_scope': 'research', 'start_paused': True})
        assert rejected.status_code == 409 and '尚无个人 Skill' in rejected.json()['detail']
        assert '--project-key' in rejected.json()['detail']
        assert '--use-default-workflow' in rejected.json()['detail']
        baseline = client.post('/runtime/tasks', json={
            'prompt': '合成任务', 'skill_scope': 'research', 'project_key': '空白项目',
            'use_default_workflow': True, 'start_paused': True}).raise_for_status().json()
        baseline_task = RuntimeStore(Store(tmp_path / 'tickets.sqlite3')).task(baseline['task_id'])
        assert baseline_task['status'] == 'paused'
        assert baseline_task['skill_version'] is None and baseline_task['skill_scope'] == 'research'
        assert baseline_task['observation_scope'] == str(inbox)
        task = client.post('/runtime/tasks', json={'prompt': '解释一个普通问题', 'start_paused': True}).raise_for_status().json()
        store = Store(tmp_path / 'tickets.sqlite3')
        record = RuntimeStore(store).task(task['task_id'])
        assert record['skill_version'] is None and record['skill_scope'] is None
        for item in library:
            assert Path(item['skill_path']).read_bytes() == client.get(
                '/skill-library/' + item['version'] + '/file', params={'path': 'SKILL.md'}).raise_for_status().content
        with store.session() as db:
            assert db.execute('''SELECT count(*) FROM skill_installations i
                JOIN skill_versions v ON i.version=v.id WHERE v.markdown <> '' ''').fetchone()[0] == 0
            assert db.execute('SELECT count(*) FROM skill_package_files').fetchone()[0] == 0
            assert db.execute('SELECT count(*) FROM tickets').fetchone()[0] == 0
            assert db.execute('SELECT count(*) FROM model_calls').fetchone()[0] == 0
    assert SkillVersions(store).current(str(inbox)) is None


def test_old_database_loads_saved_personal_version_without_source_files(tmp_path):
    store = Store(tmp_path / 'tickets.sqlite3')
    Memory(store)
    initialize_version_tables(store)
    original = '# 合成旧个人流程\n\n只能使用此历史正文。'
    with store.session() as db:
        db.execute('INSERT INTO skill_versions(id,markdown) VALUES (?,?)', (BASELINE, original))
        db.execute("INSERT INTO skill_versions(id,markdown,parent,scope) VALUES ('old-candidate','旧候选',?,'scope')", (BASELINE,))
        db.execute("INSERT INTO settings VALUES ('historical-binding','old-candidate')")
    skills = SkillVersions(store)
    assert skills.current('scope') == BASELINE
    assert skills.get(BASELINE)['markdown'] == original
    assert skills.get('old-candidate')['identity']['category'] == 'personal'
    assert SkillVersions(store, WEEKLY).current('scope') is None
    with store.session() as db:
        assert db.execute("SELECT value FROM settings WHERE key='historical-binding'").fetchone()[0] == 'old-candidate'
        assert db.execute('SELECT count(*) FROM skill_versions').fetchone()[0] == 2


def test_product_skill_directory_contains_no_personal_templates():
    from personal_ai.skills import registry
    root = Path(registry.__file__).parent / 'builtins'
    assert {item.name for item in root.iterdir() if item.is_dir()} == {'skill-installer', 'find-skills'}


def test_builtin_explicit_call_needs_no_trial_or_project_and_grants_no_installation(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=workspace)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        choices = client.get('/runtime/skills').json()
        installer = next(item for item in choices if item['alias'] == 'skill-installer')
        result = client.post('/runtime/tasks', json={'prompt': '介绍安装方式，不执行安装',
            'skill_scope': 'installed', 'skill_version': installer['version'], 'start_paused': True})
        assert result.status_code == 202, result.text
        task_id = result.json()['task_id']
        assert client.get(f'/runtime/tasks/{task_id}/skill-management').json()['items'] == []
        store = Store(tmp_path / 'tickets.sqlite3')
        with store.session() as db:
            event = db.execute("SELECT detail FROM runtime_events WHERE task_id=? AND type='installed_skill_selected'", (task_id,)).fetchone()
            assert event is not None
            assert db.execute('SELECT count(*) FROM skill_management_requests').fetchone()[0] == 0
            assert db.execute('SELECT count(*) FROM installed_skill_bindings').fetchone()[0] == 0
            assert db.execute('SELECT count(*) FROM model_calls').fetchone()[0] == 0
        item = client.get('/skill-library/' + installer['version']).json()
        assert item['status'] == 'pending' and item['review'] is None


@pytest.mark.parametrize('scope', ['state', 'user'])
def test_local_directory_discovery_requires_explicit_install(tmp_path, monkeypatch, scope):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    home = tmp_path / 'home'
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: home))
    root = tmp_path / 'skill-sources' if scope == 'state' else home / '.personal-ai' / 'skills'
    source = root / 'reader'
    source.mkdir(parents=True)
    entry = source / 'SKILL.md'
    description = '解释本地流程 收到核对请求时'
    trigger = '收到核对请求时' + '文' * 1600
    entry.write_text(f'---\nname: reader\ndescription: 解释本地流程\nwhen_to_use: {trigger}\n'
                     'argument-hint: "[文件]"\n---\n# 原始正文\n')
    expected_description = (description + '文' * 1600)[:1536]
    (root / 'linked').symlink_to(source, target_is_directory=True)
    for dirname in ('bad<name>', 'bad  spacing', 'trailing ', 'bad\u200bname', 'bad\ue000name'):
        invalid = root / dirname
        invalid.mkdir()
        (invalid / 'SKILL.md').write_text('---\nname: visible-alias\n---\n# 正文\n', encoding='utf-8')
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=tmp_path)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        invalid_paths = client.get('/runtime/doctor').raise_for_status().json()['skill_directories_with_invalid_names']
        assert set(invalid_paths) == {str(root / name) for name in (
            'bad<name>', 'bad  spacing', 'trailing ', 'bad\u200bname', 'bad\ue000name',
        )}
        choices = client.get('/runtime/skills').raise_for_status().json()
        assert [row for row in choices if row['scope'] == 'local-source'] == [
            {'alias': 'reader', 'scope': 'local-source', 'directory': str(source), 'description': expected_description,
             'argument-hint': '[文件]', 'entry_sha256': sha256(entry.read_bytes()).hexdigest()}
            | ({'personal_source': True} if scope == 'user' else {}),
        ]
        if scope == 'user':
            assert choices == client.get('/runtime/skills', params={'project_key': str(inbox)}).json()
        assert {row['alias'] for row in client.get('/skill-library').json()['items']} == {
            'skill-installer', 'find-skills',
        }
        installed = client.post('/skill-library/local', json={'directory': str(source)}).raise_for_status().json()
        entry.write_text('# 更新后的源文件\n')
        choices = client.get('/runtime/skills').raise_for_status().json()
        assert [row for row in choices if row['alias'] == 'reader'] == [
            {'alias': 'reader', 'scope': 'installed', 'category': 'external', 'version': installed['version'], 'description': expected_description,
             'argument-hint': '[文件]'} | ({'personal_source': True} if scope == 'user' else {}),
        ]
        assert '# 原始正文' in Path(installed['skill_path']).read_text()
    if scope == 'user':
        other_state = tmp_path / 'other-state'
        other_state.mkdir()
        other_library = SkillLibrary(Store(other_state / 'state.sqlite3'))
        assert other_library.discover_local_sources() == [
            {'alias': 'reader', 'scope': 'local-source', 'directory': str(source),
             'description': '# 更新后的源文件', 'personal_source': True,
             'entry_sha256': sha256(entry.read_bytes()).hexdigest()},
        ]


def test_skill_name_diagnostics_only_report_visible_real_skill_directories(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path / 'home'))
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    project = tmp_path / 'project'
    subprocess.run(['git', 'init', '-q', str(project)], check=True)
    sibling = project / 'sibling'
    current = project / 'current'
    invalid = []
    for directory in (project, current, sibling):
        skill = directory / '.claude' / 'skills' / 'bad<name>'
        skill.mkdir(parents=True)
        (skill / 'SKILL.md').write_text('# 正文\n', encoding='utf-8')
        invalid.append(str(skill))
    root = current / '.claude' / 'skills'
    (root / 'empty<directory>').mkdir()
    (root / 'ordinary<file>').touch()
    (root / 'linked<directory>').symlink_to(root / 'bad<name>', target_is_directory=True)
    (root / 'linked<entry>').mkdir()
    (root / 'linked<entry>' / 'SKILL.md').symlink_to(root / 'bad<name>' / 'SKILL.md')
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=tmp_path)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        params = {'project_key': str(current)}
        field = 'skill_directories_with_invalid_names'
        assert client.get('/runtime/doctor').raise_for_status().json()[field] == []
        assert client.get('/runtime/doctor', params=params).raise_for_status().json()[field] == invalid[:2]
        diagnostics = '/runtime/skills/diagnostics'
        assert client.get(diagnostics, params=params).raise_for_status().json()[field] == invalid[:2]
        assert client.get(diagnostics, params=params, headers={'Authorization': 'Bearer wrong'}).status_code == 401


def test_invalid_declared_skill_names_report_entry_and_keep_directory_alias(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path / 'home'))
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    root = tmp_path / 'skill-sources'
    invalid_entries = []
    for folder, name in (('reader', 'bad<name>'), ('viewer', 'bad\u200bname'),
                         ('helper', 'bad  spacing'), ('legacy', 'UpperCase')):
        entry = root / folder / 'SKILL.md'
        entry.parent.mkdir(parents=True)
        entry.write_text(f'---\nname: "{name}"\n---\n# 正文\n', encoding='utf-8')
        if folder != 'legacy':
            invalid_entries.append(str(entry))
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=tmp_path)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        for path in ('/runtime/skills/diagnostics', '/runtime/doctor'):
            data = client.get(path).raise_for_status().json()
            assert data['skill_directories_with_invalid_names'] == []
            assert data['skill_entries_with_invalid_declared_names'] == sorted(invalid_entries)
        skills = client.get('/runtime/skills').raise_for_status().json()
        assert {item['alias'] for item in skills if item['scope'] == 'local-source'} == {
            'reader', 'viewer', 'helper', 'legacy',
        }


def test_malformed_skill_metadata_is_reported_in_scope_and_disappears_after_fix(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path / 'home'))
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    project = tmp_path / 'project'
    local = tmp_path / 'skill-sources' / 'broken-local' / 'SKILL.md'
    nested = project / '.claude' / 'skills' / 'broken-project' / 'SKILL.md'
    for entry in (local, nested):
        entry.parent.mkdir(parents=True)
        entry.write_text('---\nname: [\n---\n# 正文\n', encoding='utf-8')
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=tmp_path)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        field = 'skill_entries_with_invalid_metadata'
        params = {'project_key': str(project)}
        diagnostics = '/runtime/skills/diagnostics'
        assert client.get(diagnostics).raise_for_status().json()[field] == [str(local)]
        assert client.get('/runtime/doctor', params=params).raise_for_status().json()[field] == [str(local), str(nested)]
        assert all(not item['alias'].startswith('broken-') for item in
                   client.get('/runtime/skills', params=params).raise_for_status().json())
        nested.write_text('---\nname: repaired\n---\n# 正文\n', encoding='utf-8')
        assert client.get(diagnostics, params=params).raise_for_status().json()[field] == [str(local)]
        assert 'repaired' in {item['alias'] for item in
                              client.get('/runtime/skills', params=params).raise_for_status().json()}


@pytest.mark.parametrize('personal_folder', ['reader', 'personal-reader'])
def test_first_invocation_can_import_personal_skill_after_same_name_project_install(
        tmp_path, monkeypatch, personal_folder):
    home = tmp_path / 'home'
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: home))
    project = tmp_path / 'project'
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    personal = home / '.personal-ai' / 'skills' / personal_folder
    project_skill = project / '.claude' / 'skills' / 'reader'
    for directory, content in ((personal, '个人'), (project_skill, '项目')):
        directory.mkdir(parents=True)
        (directory / 'SKILL.md').write_text(f'---\nname: reader\n---\n# {content}\n')
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=project)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        project_install = client.post('/skill-library/local', json={'directory': str(project_skill)})
        project_version = project_install.raise_for_status().json()['version']
        params = {'project_key': str(project)}
        choices = client.get('/runtime/skills', params=params).raise_for_status().json()
        source = next(item for item in choices if item.get('personal_source'))
        request = {'directory': str(personal), 'alias': source.get('install_alias', source['alias'])}
        installed = client.post('/skill-library/local', json=request | {'for_invocation': True}).raise_for_status().json()
        assert installed['source']['path'] == str(personal)
        assert installed['version'] != project_version
        refreshed = client.get('/runtime/skills', params=params).raise_for_status().json()
        choice = next(item for item in refreshed if item.get('personal_source'))
        assert choice['version'] == installed['version']
        assert choice['invocation_alias'] == 'reader'
        assert choice.get('alternate_alias', 'reader') == personal_folder
        assert any(item.get('version') == project_version for item in refreshed)


@pytest.mark.parametrize('location', ['state', 'personal', 'project'])
@pytest.mark.parametrize('legacy', [False, True])
def test_skill_discovery_and_frozen_install_support_declared_and_directory_names(tmp_path, monkeypatch, location, legacy):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    home = tmp_path / 'home'
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: home))
    project = tmp_path / 'project'
    subprocess.run(['git', 'init', '-q', str(project)], check=True)
    root = {'state': tmp_path / 'skill-sources', 'personal': home / '.personal-ai' / 'skills',
            'project': project / '.claude' / 'skills'}[location]
    source = root / 'folder-reader'
    source.mkdir(parents=True)
    entry = source / 'SKILL.md'
    entry.write_text('---\nname: read-plan\n---\n# 阅读计划\n')
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=tmp_path)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        def choices():
            return client.get('/runtime/skills', params={'project_key': str(project)}).raise_for_status().json()

        discovered = next(row for row in choices() if row.get('directory') == str(source))
        assert (discovered['alias'], discovered['alternate_alias']) == ('read-plan', 'folder-reader')
        request = {'directory': str(source)}
        if legacy:
            request['alias'] = 'folder-reader'
        installed = client.post('/skill-library/local', json=request).raise_for_status().json()
        entry.write_text('---\nname: renaming-source\n---\n# 新版\n')
        choice = next(row for row in choices() if row.get('version') == installed['version'])
        assert (choice['alias'], choice['alternate_alias']) == (
            ('folder-reader', 'read-plan') if legacy else ('read-plan', 'folder-reader'))
        assert choice.get('personal_source', False) is (location == 'personal')


def test_skill_listing_uses_first_body_line_from_frozen_version(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    source = tmp_path / 'skill-sources' / 'first-line'
    source.mkdir(parents=True)
    entry = source / 'SKILL.md'
    entry.write_text('---\nwhen_to_use: 核对请求\n---\n\n  首个非空行  \n第二行\n')
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=tmp_path)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        def listing():
            return next(row for row in client.get('/runtime/skills').raise_for_status().json()
                        if row['alias'] == 'first-line')

        assert listing()['description'] == '首个非空行 核对请求'
        installed = client.post('/skill-library/local', json={'directory': str(source)}).raise_for_status().json()
        entry.write_text('变更后的源文件\n')
        assert listing()['version'] == installed['version']
        assert listing()['description'] == '首个非空行 核对请求'
        frozen = Path(installed['skill_path'])
        frozen.chmod(0o600)
        frozen.write_text('变更后的冻结文件\n')
        assert listing()['description'] == '首个非空行 核对请求'


def test_project_directory_discovery_requires_selected_absolute_path(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    project = tmp_path / 'project'
    source = project / '.claude' / 'skills' / 'project-reader'
    source.mkdir(parents=True)
    subprocess.run(['git', 'init', '-q', str(project)], check=True)
    (source / 'SKILL.md').write_text('---\ndescription: 解释此项目\n---\n# 正文\n')
    linked_project = tmp_path / 'linked-project'
    linked_project.mkdir()
    subprocess.run(['git', 'init', '-q', str(linked_project)], check=True)
    (linked_project / '.claude').symlink_to(project / '.claude', target_is_directory=True)
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=tmp_path)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        def discovered(key):
            response = client.get('/runtime/skills', params={'project_key': key})
            return [row for row in response.raise_for_status().json() if row['scope'] == 'project-source']

        assert discovered('project') == []
        assert discovered(str(linked_project)) == []
        assert discovered(str(project)) == [{
            'alias': 'project-reader', 'scope': 'project-source', 'directory': str(source),
            'description': '解释此项目', 'entry_sha256': sha256((source / 'SKILL.md').read_bytes()).hexdigest(),
        }]
        installed = client.post('/skill-library/local', json={'directory': str(source)}).raise_for_status().json()
        assert installed['alias'] == 'project-reader'
        assert discovered(str(project)) == []
        version = installed['version']
        task = {'prompt': '按项目流程准备', 'skill_scope': 'installed',
                'skill_version': version, 'start_paused': True, 'model_call_limit': 0}
        for key in (None, str(project), str(inbox)):
            params = {'project_key': key} if key else {}
            choices = client.get('/runtime/skills', params=params).raise_for_status().json()
            assert version in {item['version'] for item in choices if item.get('alias') == 'project-reader'}
            assert client.post('/runtime/tasks', json=task | params).status_code == 202
        assert client.get('/installed-skill-bindings', params={'project_key': str(inbox)}).json()['items'] == []


def test_project_directory_discovery_includes_parent_repository_skills(tmp_path):
    repository = tmp_path / 'repository'
    nested = repository / 'packages' / 'frontend'
    nested.mkdir(parents=True)
    subprocess.run(['git', 'init', '-q', str(repository)], check=True)
    root_source = repository / '.claude' / 'skills' / 'reader'
    nested_source = nested / '.claude' / 'skills' / 'reader'
    root_source.mkdir(parents=True)
    nested_source.mkdir(parents=True)
    (root_source / 'SKILL.md').write_text('---\ndescription: 根目录技能\n---\n# 根\n')
    (nested_source / 'SKILL.md').write_text('---\ndescription: 子目录技能\n---\n# 子目录\n')
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=tmp_path)

    def choices(client, project):
        return client.get('/runtime/skills', params={'project_key': str(project)}).raise_for_status().json()

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        discovered = [item for item in choices(client, nested) if item['scope'] == 'project-source']
        assert {(item['alias'], item['directory']) for item in discovered} == {
            ('reader', str(nested_source)), ('reader', str(root_source)),
        }
        nested_item = next(item for item in discovered if item['directory'] == str(nested_source))
        qualified = 'packages/frontend:reader'
        assert nested_item['invocation_alias'] == qualified
        root_install = client.post('/skill-library/local', json={
            'directory': str(root_source), 'alias': 'reader',
        }).raise_for_status().json()
        nested_install = client.post('/skill-library/local', json={
            'directory': str(nested_source), 'alias': nested_item['install_alias'],
        }).raise_for_status().json()
        assert root_install['version'] != nested_install['version']
        client.put('/installed-skill-bindings', json={
            'project_key': str(nested), 'version': nested_install['version'],
        }).raise_for_status()
        (nested_source / 'SKILL.md').write_text('# 更新后的源文件\n')
        updated = client.post('/skill-library/local', json={
            'directory': str(nested_source), 'alias': nested_item['install_alias'],
        }).raise_for_status().json()
        assert updated['version'] != nested_install['version']

    (nested / '.claude').rename(nested / '.claude-retired')
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        installed = {item['alias']: item['version'] for item in choices(client, nested) if item['scope'] == 'installed'}
        assert installed['reader'] == root_install['version']
        assert installed[qualified] == nested_install['version']
        assert qualified not in {item['alias'] for item in choices(client, repository)}


@pytest.mark.parametrize('separator', [' ', '\n\n'])
def test_linked_worktree_uses_main_root_skills_only_when_its_own_directory_is_missing(tmp_path, separator):
    main = tmp_path / f'主{separator}checkout'
    linked = tmp_path / f'子{separator}checkout'
    subprocess.run(['git', 'init', '-q', str(main)], check=True)
    subprocess.run(['git', '-C', str(main), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                    'commit', '-q', '--allow-empty', '-m', 'fixture'], check=True)
    subprocess.run(['git', '-C', str(main), 'worktree', 'add', '-q', '--detach', str(linked)], check=True)
    shared = main / '.claude/skills/shared-reader'
    shared.mkdir(parents=True)
    (shared / 'SKILL.md').write_text('# 主检出技能\n')
    nested = linked / 'frontend'
    skill = nested / '.claude/skills/nested-reader'
    skill.mkdir(parents=True)
    (skill / 'SKILL.md').write_text('# 子目录技能\n')
    library = SkillLibrary(Store(tmp_path / 'state.sqlite3'))

    def sources(project):
        return {item['alias']: item['directory'] for item in library.discover_project_sources(str(project))}

    assert sources(linked) == {'shared-reader': str(shared)}
    assert sources(nested) == {'shared-reader': str(shared), 'nested-reader': str(skill)}
    own = linked / '.claude/skills'
    own.mkdir(parents=True)
    assert sources(linked) == {}
    own.rmdir()
    own.symlink_to(main / '.claude/skills', target_is_directory=True)
    assert sources(linked) == {}


@pytest.mark.parametrize('legacy_root', [False, True])
def test_unique_nested_skill_prefers_declared_name_and_keeps_qualified_directory_name(tmp_path, monkeypatch, legacy_root):
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path / 'home'))
    repository = tmp_path / 'repository'
    nested = repository / 'frontend'
    source = nested / '.claude' / 'skills' / 'folder-reader'
    source.mkdir(parents=True)
    subprocess.run(['git', 'init', '-q', str(repository)], check=True)
    entry = source / 'SKILL.md'
    entry.write_text('---\nname: read-plan\n---\n# 项目计划\n')
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=tmp_path)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        def choices(project):
            return client.get('/runtime/skills', params={'project_key': str(project)}).raise_for_status().json()

        discovered = next(row for row in choices(nested) if row.get('directory') == str(source))
        assert discovered['alias'] == 'read-plan'
        assert 'invocation_alias' not in discovered
        assert discovered['alternate_alias'] == 'folder-reader'
        assert discovered['qualified_alias'] == 'frontend:folder-reader'
        version = client.post('/skill-library/local', json={
            'directory': str(source), 'alias': discovered['install_alias'],
        }).raise_for_status().json()['version']
        entry.write_text('---\nname: renamed\n---\n# 已修改源文件\n')
        choice = next(row for row in choices(nested) if row['alias'] == 'read-plan')
        assert choice['version'] == version
        assert choice['alternate_alias'] == 'folder-reader'
        assert choice['qualified_alias'] == 'frontend:folder-reader'
        assert not {'read-plan', 'frontend:folder-reader'} & {row['alias'] for row in choices(repository)}

        root_alias = 'root-reader' if legacy_root else 'folder-reader'
        root_source = repository / '.claude' / 'skills' / root_alias
        root_source.mkdir(parents=True)
        (root_source / 'SKILL.md').write_text('---\nname: read-plan\n---\n# 仓库根技能\n'
                                              if legacy_root else '# 仓库根技能\n')
        if legacy_root:
            root_version = client.post('/skill-library/local', json={
                'directory': str(root_source), 'alias': root_alias,
            }).raise_for_status().json()['version']
            root_choice = next(row for row in choices(nested) if row['alias'] == root_alias)
            assert root_choice['version'] == root_version
            assert root_choice['alternate_alias'] == 'read-plan'
        choice = next(row for row in choices(nested) if row['alias'] == 'frontend:folder-reader')
        assert choice['version'] == version
        assert 'alternate_alias' not in choice
        assert 'read-plan' not in {row['alias'] for row in choices(nested)}


def test_nested_project_path_with_spaces_keeps_skill_names_after_import(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path / 'home'))
    repository = tmp_path / 'repository'
    nested = repository / 'front end'
    source = nested / '.claude' / 'skills' / 'folder-reader'
    source.mkdir(parents=True)
    subprocess.run(['git', 'init', '-q', str(repository)], check=True)
    (source / 'SKILL.md').write_text('---\nname: read-plan\n---\n# 项目计划\n')
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=tmp_path)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        def choices(project):
            return client.get('/runtime/skills', params={'project_key': str(project)}).raise_for_status().json()

        discovered = next(row for row in choices(nested) if row.get('directory') == str(source))
        version = client.post('/skill-library/local', json={
            'directory': str(source), 'alias': discovered.get('install_alias', discovered['alias']),
        }).raise_for_status().json()['version']
        assert all(row['alias'] != 'read-plan' for row in choices(repository))
        choice = next(row for row in choices(nested) if row['alias'] == 'read-plan')
        assert choice['version'] == version
        assert choice['alternate_alias'] == 'folder-reader'


@pytest.mark.parametrize('git_project', [False, True])
def test_runtime_skill_discovery_uses_completed_file_access_in_the_same_interactive_chain(
        tmp_path, monkeypatch, git_project):
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path / 'home'))
    project = tmp_path / 'project'
    project.mkdir()
    if git_project:
        subprocess.run(['git', 'init', '-q', str(project)], check=True)
    else:
        (tmp_path / '.git').mkdir()
        (project / '.git').write_text('gitdir: ./missing-git-directory\n')
    child = project / 'child'
    nested = child / '.claude' / 'skills' / 'child-reader'
    child.mkdir()
    target = child / 'private-name.txt'
    target.write_text('材料')
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=tmp_path)

    from personal_ai.runtime.contracts import ToolCall

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))

        def submit(previous_task_id=None):
            body = {'prompt': '核对目录', 'project_key': str(project), 'start_paused': True}
            if previous_task_id is not None:
                version = next(row['version'] for row in client.get('/runtime/skills').json()
                               if row['alias'] == 'skill-installer')
                body.update(previous_task_id=previous_task_id, skill_scope='installed', skill_version=version)
            return client.post('/runtime/tasks', json=body).raise_for_status().json()

        def aliases(task_id, project_key=project):
            response = client.get('/runtime/skills', params={'project_key': str(project_key), 'task_id': task_id})
            return {row['alias'] for row in response.raise_for_status().json()}

        task = submit()
        failed = runtime.record_tool_call(task['task_id'], task['session_id'], ToolCall('failed', 'read'), status='dispatched')
        runtime.finish_tool_call(failed, status='failed', project_file=target)
        assert 'child-reader' not in aliases(task['task_id'])
        first = runtime.complete_reply(task['task_id'], task['session_id'], '先前回复', turn_detail={})
        read = runtime.record_tool_call(task['task_id'], task['session_id'], ToolCall('read', 'read'), status='dispatched')
        runtime.finish_tool_call(read, status='ok', project_file=target)
        assert 'child-reader' not in aliases(task['task_id'])
        nested.mkdir(parents=True)
        (nested / 'SKILL.md').write_text('# 子目录流程\n')
        assert 'child-reader' in aliases(task['task_id'])
        assert 'child-reader' not in aliases(submit()['task_id'])
        assert 'child-reader' not in aliases(task['task_id'], tmp_path)
        runtime.complete_reply(task['task_id'], task['session_id'], '读后回复', turn_detail={})

        def fork(task_id, artifact=None):
            body = {} if artifact is None else {'artifact_id': artifact}
            return client.post(f'/runtime/tasks/{task_id}/fork', json=body).raise_for_status().json()['task_id']

        early = fork(task['task_id'], first['id'])
        late = fork(task['task_id'])
        assert 'child-reader' not in aliases(early)
        assert 'child-reader' in aliases(late)
        assert runtime.permission_broker(late).capabilities == frozenset()
        branch_replies = [item for item in runtime.artifacts(late) if item['kind'] == 'runtime_response']
        early_branch_reply = min(item['id'] for item in branch_replies)
        assert 'child-reader' not in aliases(fork(late, early_branch_reply))
        assert 'child-reader' in aliases(fork(late))
        linked = submit(task['task_id'])
        assert 'child-reader' in aliases(linked['task_id'])
        root_skill = project / '.claude' / 'skills' / 'child-reader'
        root_skill.mkdir(parents=True)
        (root_skill / 'SKILL.md').write_text('# 根目录流程\n')
        params = {'project_key': str(project), 'task_id': task['task_id']}
        choices = client.get('/runtime/skills', params=params).raise_for_status().json()
        names = {item.get('invocation_alias', item['alias']) for item in choices}
        assert {'child-reader', 'child:child-reader'} <= names
        subprocess.run(['git', 'init', '-q', str(child)], check=True)
        choices = client.get('/runtime/skills', params=params).raise_for_status().json()
        assert all(item.get('directory') != str(nested) for item in choices)


def test_first_invocation_rechecks_source_flag_before_installing(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    source = tmp_path / 'skill-sources' / 'reader'
    source.mkdir(parents=True)
    entry = source / 'SKILL.md'
    entry.write_text('# 原本可调用\n')
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=tmp_path)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        choices = client.get('/runtime/skills').raise_for_status().json()
        selected = next(row for row in choices if row['alias'] == 'reader')
        entry.write_text('---\nuser-invocable: false\n---\n# 仅供模型\n')
        request = {'directory': selected['directory'], 'alias': selected['alias']}
        rejected = client.post('/skill-library/local', json=request | {'for_invocation': True})
        assert rejected.status_code == 409 and '关闭用户直接调用' in rejected.json()['detail']
        assert all(row['alias'] != 'reader' for row in client.get('/skill-library').json()['items'])
        installed = client.post('/skill-library/local', json=request).raise_for_status().json()
        assert installed['metadata']['user-invocable'] is False


def test_first_invocation_requires_fresh_confirmation_if_skill_entry_changes(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    source = tmp_path / 'skill-sources' / 'reader'
    source.mkdir(parents=True)
    entry = source / 'SKILL.md'
    original = b'# Original instructions\n'
    entry.write_bytes(original)
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=tmp_path)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        def discovery():
            return next(row for row in client.get('/runtime/skills').raise_for_status().json() if row['alias'] == 'reader')

        selected = discovery()
        entry.write_bytes(b'# Revised instructions\n')
        request = {'directory': str(source), 'alias': 'reader', 'for_invocation': True}
        old_digest = sha256(original).hexdigest()
        rejected = client.post('/skill-library/local', json=request | {'expected_entry_sha256': old_digest})
        assert rejected.status_code == 409 and '已变化' in rejected.json()['detail']
        assert selected['entry_sha256'] == old_digest
        assert all(row['alias'] != 'reader' for row in client.get('/skill-library').json()['items'])
        installed = client.post('/skill-library/local', json=request | {'expected_entry_sha256': discovery()['entry_sha256']})
        assert installed.status_code == 201


def test_skill_invocation_metadata_controls_user_and_model_selection(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    hidden = tmp_path / 'hidden'
    hidden.mkdir()
    (hidden / 'SKILL.md').write_text('---\nname: hidden\nuser-invocable: false\n---\n# 隐藏\n')
    automatic = tmp_path / 'automatic'
    automatic.mkdir()
    (automatic / 'SKILL.md').write_text('---\nname: automatic\ndisable-model-invocation: true\n---\n# 手动\n')
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=tmp_path)
    with TestClient(create_app(tmp_path, inbox, 'test-token', runner), headers=AUTH) as client:
        hidden_item = client.post('/skill-library/local', json={'directory': str(hidden)}).raise_for_status().json()
        automatic_item = client.post('/skill-library/local', json={'directory': str(automatic)}).raise_for_status().json()
        aliases = {item['alias'] for item in client.get('/runtime/skills').json()}
        assert 'hidden' not in aliases
        assert 'automatic' in aliases
        rejected = client.post('/runtime/tasks', json={
            'prompt': '不能直接调用', 'skill_scope': 'installed', 'skill_version': hidden_item['version'],
            'start_paused': True,
        })
        assert rejected.status_code == 409 and '关闭用户直接调用' in rejected.json()['detail']
        project = '项目甲'
        store = Store(tmp_path / 'tickets.sqlite3')
        library = SkillLibrary(store)
        runtime = RuntimeStore(store)
        library.bind(project, automatic_item['version'])
        def submit(mode):
            return client.post('/runtime/tasks', json={'prompt': '普通项目任务', 'project_key': project,
                                                       'mode': mode, 'start_paused': True}).raise_for_status().json()

        for mode in ('interactive', 'background'):
            task = submit(mode)
            assert runtime.task(task['task_id'])['skill_version'] is None
            assert not runtime.skill_catalog(task['task_id'])
        manual = client.post('/runtime/tasks', json={
            'prompt': '手动选择', 'project_key': project, 'skill_scope': 'installed',
            'skill_version': automatic_item['version'], 'start_paused': True,
        }).raise_for_status().json()
        assert runtime.task(manual['task_id'])['skill_version'] == automatic_item['version']
        library.bind(project, hidden_item['version'])
        background = submit('background')
        assert runtime.task(background['task_id'])['skill_version'] == hidden_item['version']
        assert not runtime.skill_catalog(background['task_id'])
        bound = submit('interactive')
        assert runtime.task(bound['task_id'])['skill_version'] is None
        assert runtime.skill_catalog(bound['task_id']) == {
            'hidden': {'version': hidden_item['version'], 'description': '# 隐藏',
                       'digest': hidden_item['digest'], 'rules_digest': None},
        }
        assert '# 隐藏' not in [message.content for message in runtime.messages(bound['session_id'])]
        digest = runtime.task(bound['task_id'])['project_digest']
        assert library.model_document(digest, hidden_item['version'])['markdown'] == '# 隐藏\n'
        with pytest.raises(StateConflict, match='未授权'):
            library.model_document(digest, automatic_item['version'])

        library.unbind(project, hidden_item['version'])
        assert 'hidden' in runtime.skill_catalog(bound['task_id'])
        with pytest.raises(StateConflict, match='未授权'):
            library.model_document(digest, hidden_item['version'])


def test_local_install_uses_frozen_snapshot_after_source_is_removed(tmp_path):
    source = tmp_path / 'incoming-skill'
    source.mkdir()
    (source / 'SKILL.md').write_text('---\nname: local-demo\ndescription: local demo\n---\n# 本地 Skill\n')
    store = Store(tmp_path / 'tickets.sqlite3')
    Memory(store)
    library = SkillLibrary(store, tmp_path / 'skills')

    installed = library.install_local(source, for_invocation=True)
    source.rename(tmp_path / 'source-removed')

    document = library.trial_document(installed['version'])
    resources = library.runtime_resources(installed['version'])
    assert '# 本地 Skill' in document['markdown']
    assert (resources['root'] / 'SKILL.md').is_file()
