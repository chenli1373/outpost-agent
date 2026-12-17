from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
import subprocess

import pytest
from fastapi.testclient import TestClient

from personal_ai.adapters.pi.runner import PiRunner
from personal_ai.persistence.database import Store, StateConflict
from personal_ai.skills.library import SkillLibrary
from personal_ai.interfaces.http.api import create_app


@pytest.fixture
def setup(tmp_path):
    root = tmp_path / 'reader'
    root.mkdir()
    (root / 'SKILL.md').write_bytes(b'---\r\nname: reader\r\ncategory: builtin\r\n---\r\nRead sources.\r\n')
    return SkillLibrary(Store(tmp_path / 'state.sqlite3')), root


def test_original_snapshot_identity_and_restart(setup):
    library, root = setup
    first = library.install_local(root)
    assert first['category'] == 'external' and first['status'] == 'pending'
    assert first['source']['adapted'] is False
    again = library.install_local(root)
    assert again['already_installed'] and again['version'] == first['version']
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM skill_package_files').fetchone()[0] == 0
        assert db.execute('SELECT markdown FROM skill_versions WHERE id=?', (first['version'],)).fetchone()[0] == ''
    assert Path(first['skill_path']).read_bytes() == (root / 'SKILL.md').read_bytes()
    (root / 'SKILL.md').write_text('# New version')
    updated = library.install_local(root)
    assert updated['skill_id'] == first['skill_id']
    assert updated['version'] != first['version'] and updated['status'] == 'pending'
    with library.store.session() as db:
        assert db.execute('SELECT parent FROM skill_versions WHERE id=?', (updated['version'],)).fetchone()[0] == first['version']
    reopened = SkillLibrary(library.store)
    assert len(reopened.list()) == 2
    assert reopened.detail(first['version'])['digest'] == first['digest']


def test_personal_install_updates_linked_rules_and_keeps_old_snapshot(tmp_path):
    library = SkillLibrary(Store(tmp_path / 'state.sqlite3'))
    root = tmp_path / 'reader'
    root.mkdir()
    entry = root / 'SKILL.md'
    rules = tmp_path / 'rules.md'
    entry.write_text('# 原导读')
    rules.write_text('核对原始调用')
    first = library.install_local(root, personal=True, rules_path=rules)
    library.bind('项目甲', first['version'])
    rules.write_text('核对调用和返回值')
    rules_only = library.install_local(root, personal=True)
    assert rules_only['version'] != first['version'] and rules_only['digest'] == first['digest']
    assert library.install_local(root, personal=True, rules_path=rules)['version'] == rules_only['version']
    assert library.trial_document(rules_only['version'])['acceptance_rules']['text'] == '核对调用和返回值'
    entry.write_text('# 新导读')
    updated = library.install_local(root, personal=True, rules_path=rules)
    assert updated['version'] != first['version'] and updated['status'] == 'pending'
    assert library.install_local(root, personal=True, rules_path=rules)['version'] == updated['version']
    assert library.bindings('项目甲')[0]['version'] == first['version']
    assert library.trial_document(first['version'])['acceptance_rules']['text'] == '核对原始调用'
    assert library.trial_document(updated['version'])['acceptance_rules']['text'] == '核对调用和返回值'
    rules.unlink()
    entry.write_text('# 第三版导读')
    with pytest.raises(StateConflict, match='非空 UTF-8'):
        library.install_local(root, personal=True, rules_path=rules)
    with pytest.raises(StateConflict, match='原验收规则'):
        library.install_local(root, personal=True)
    assert {item['version'] for item in library.list()} == {first['version'], rules_only['version'], updated['version']}


def test_install_with_rules_is_limited_to_personal_skills(tmp_path):
    library = SkillLibrary(Store(tmp_path / 'state.sqlite3'))
    root = tmp_path / 'reader'
    root.mkdir()
    (root / 'SKILL.md').write_text('# 原导读')
    rules = tmp_path / 'rules.md'
    rules.write_text('核对源码')
    with pytest.raises(StateConflict, match='仅维护个人'):
        library.install_local(root, rules_path=rules)
    assert library.list() == []


def test_refresh_reports_local_entry_changes_against_latest_registration(setup):
    library, root = setup
    first = library.install_local(root)['version']
    entry = root / 'SKILL.md'
    (root / 'notes.txt').write_text('仅改动资源', encoding='utf-8')
    assert library.source_entry_updates([first]) == {}
    entry.write_text('# 更新正文', encoding='utf-8')
    assert library.source_entry_updates([first]) == {first: {'directory': str(root), 'personal': False}}
    assert len(library.list()) == 1
    second = library.install_local(root)['version']
    assert library.source_entry_updates([first, second]) == {}
    other = root.parent / 'other.md'
    entry.rename(other)
    entry.symlink_to(other)
    assert library.source_entry_updates([first, second]) == {}


def test_reinstalling_exact_local_snapshot_updates_unbound_default(setup, tmp_path):
    library, root = setup
    entry = root / 'SKILL.md'
    original = entry.read_bytes()
    first = library.install_local(root)
    entry.write_text('# 新版', encoding='utf-8')
    second = library.install_local(root)
    project = str(tmp_path / 'fixed-project')
    library.bind(project, second['version'])

    entry.write_bytes(original)
    assert library.source_entry_updates([second['version']])
    reused = library.install_local(root)
    assert reused['already_installed'] and reused['version'] == first['version']
    assert len(library.list()) == 2
    reopened = SkillLibrary(library.store)
    reopened.sync_named_paths()
    assert reopened.callable_versions() == [{'alias': 'reader', 'version': first['version']}]
    assert reopened.callable_versions(project) == [{'alias': 'reader', 'version': second['version']}]
    assert reopened.source_entry_updates([first['version'], second['version']]) == {}
    assert Path(reused['skill_path']).read_bytes() == original

    entry.write_text('# 后续版本', encoding='utf-8')
    third = reopened.install_local(root)
    assert reopened.callable_versions() == [{'alias': 'reader', 'version': third['version']}]


def test_reinstall_cannot_change_category_or_alias(setup):
    library, root = setup
    library.install_local(root, personal=True)
    with pytest.raises(StateConflict, match='类别'):
        library.install_local(root)
    with pytest.raises(StateConflict, match='别名'):
        library.install_local(root, personal=True, alias='other')
    assert len(library.list()) == 1


def test_update_keeps_registered_alias_when_declared_name_is_not_an_alias(setup):
    library, root = setup
    first = library.install_local(root)
    entry = root / 'SKILL.md'
    entry.write_text('---\nname: Read Sources!\n---\n# 更新正文', encoding='utf-8')
    other = root.with_name('another-reader')
    other.mkdir()
    (other / 'SKILL.md').write_bytes(entry.read_bytes())
    with pytest.raises(StateConflict, match='别名须为'):
        library.install_local(other)
    with pytest.raises(StateConflict, match='别名已被其他来源使用'):
        library.install_local(other, alias='reader')
    assert library.install_local(other, alias=other.name)['alias'] == other.name
    with pytest.raises(StateConflict, match='不能隐式修改已有 Skill 别名'):
        library.install_local(root, alias='another-reader')

    updated = library.install_local(root)
    assert updated['alias'] == first['alias'] == 'reader'
    assert updated['skill_id'] == first['skill_id']
    assert updated['version'] != first['version']
    assert library.detail(first['version'])['digest'] == first['digest']
    assert library.install_local(root, alias='reader')['version'] == updated['version']


def test_updated_skill_remains_callable_by_its_directory_name(setup):
    library, root = setup
    entry = root / 'SKILL.md'
    entry.write_text('---\nname: read-sources\n---\n# 旧正文', encoding='utf-8')
    first = library.install_local(root)['version']
    entry.write_text('---\nname: Read Sources!\n---\n# 新正文', encoding='utf-8')
    updated = library.install_local(root)['version']
    metadata = library.invocation_metadata([first, updated])
    for version in (first, updated):
        assert metadata[version]['alternate_alias'] == metadata[version]['directory_alias'] == root.name


def test_name_conflict_and_failed_update_leave_old_data(setup, tmp_path):
    library, root = setup
    original = library.install_local(root)
    other = tmp_path / 'other'
    other.mkdir()
    (other / 'SKILL.md').write_bytes((root / 'SKILL.md').read_bytes())
    with pytest.raises(StateConflict, match='别名'):
        library.install_local(other)
    assert len(library.list()) == 1
    assert library.install_local(other, alias='other')['skill_id'] != original['skill_id']
    (root / 'outside.md').symlink_to(other / 'SKILL.md')
    with pytest.raises(StateConflict):
        library.install_local(root)
    assert library.detail(original['version'])['status'] == 'pending'
    assert len(library.list()) == 2


def test_concurrent_repeated_install_is_atomic(setup):
    library, root = setup
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: library.install_local(root), range(2)))
    assert results[0]['version'] == results[1]['version']
    assert sorted(x['already_installed'] for x in results) == [False, True]
    assert len(library.list()) == 1


def test_api_authentication_explicit_personal_and_query(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    skill = tmp_path / 'source'
    skill.mkdir()
    (skill / 'SKILL.md').write_text('---\nname: reader\n---\n# Read')
    with TestClient(create_app(tmp_path, inbox, 'secret')) as client:
        assert client.post('/skill-library/local', json={'directory': str(skill)}).status_code == 401
        client.headers['Authorization'] = 'Bearer secret'
        assert client.post('/skill-library/local', json={'directory': str(skill), 'category': 'builtin'}).status_code == 422
        result = client.post('/skill-library/local', json={'directory': str(skill), 'personal': True})
        assert result.status_code == 201, result.text
        item = result.json()
        assert item['category'] == 'personal' and item['status'] == 'pending'
        assert item['version'] in {row['version'] for row in client.get('/skill-library').json()['items']}
        assert client.get('/skill-library/' + item['version']).json()['files'][0]['path'] == 'SKILL.md'
        assert client.post('/skill-library/local', json={'directory': str(skill)}).status_code == 409


def test_failed_file_insert_rolls_back_identity_and_version(setup):
    import sqlite3

    library, root = setup
    with library.store.session() as db:
        db.execute("""CREATE TRIGGER reject_snapshot BEFORE INSERT ON skill_installations
                      BEGIN SELECT RAISE(ABORT, 'snapshot write failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match='snapshot write failed'):
        library.install_local(root)
    with library.store.session() as db:
        for table in ('skill_library', 'skill_installations', 'skill_versions', 'skill_package_files'):
            assert db.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 0


@pytest.mark.usefixtures("legacy_personal_skills")
def test_installation_status_does_not_grant_legacy_approval(setup):
    from personal_ai.personalization.memory import Memory
    from personal_ai.skills.registry import SkillVersions

    library, root = setup
    Memory(library.store)
    versions = SkillVersions(library.store)
    result = library.install_local(root, personal=True)
    with library.store.session() as db:
        with pytest.raises(StateConflict, match='已发布'):
            versions.require_approved(db, 'project', result['version'])
    assert library.detail(result['version'])['status'] == 'pending'


def test_saved_resource_does_not_follow_changed_source_and_checks_integrity(setup):
    library, root = setup
    original = (root / 'SKILL.md').read_bytes()
    item = library.install_local(root)
    (root / 'SKILL.md').write_text('changed')
    assert library.read_file(item['version'], 'SKILL.md')[0] == original
    with pytest.raises(KeyError):
        library.read_file(item['version'], '../SKILL.md')
    damage_skill_body(library, item, b'# corrupt')
    with pytest.raises(StateConflict, match='哈希'):
        library.read_file(item['version'], 'SKILL.md')


def test_source_migration_is_idempotent(setup):
    library, root = setup
    item = library.install_local(root)
    with library.store.session() as db:
        db.execute('DROP TABLE skill_install_sources')
    library = SkillLibrary(library.store)
    sources = library.detail(item['version'])['acquisitions']
    assert len(sources) == 1 and sources[0]['source'] == item['source']
    assert SkillLibrary(library.store).detail(item['version'])['acquisitions'] == sources


def test_file_api_returns_frozen_bytes_as_download_not_active_html(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    root = tmp_path / 'source'
    root.mkdir()
    (root / 'SKILL.md').write_text('# 原文')
    raw = b'<html><script>unexpected()</script></html>'
    (root / 'template.html').write_bytes(raw)
    with TestClient(create_app(tmp_path, inbox, 'secret')) as client:
        client.headers['Authorization'] = 'Bearer secret'
        item = client.post('/skill-library/local', json={'directory': str(root)}).json()
        route = '/skill-library/' + item['version'] + '/file'
        (root / 'template.html').write_bytes(b'changed')
        response = client.get(route, params={'path': 'template.html'})
        assert response.status_code == 200 and response.content == raw
        assert response.headers['content-type'] == 'application/octet-stream'
        assert response.headers['content-disposition'] == 'attachment'
        assert response.headers['x-content-type-options'] == 'nosniff'
        assert response.headers['etag']
        assert client.get(route, params={'path': '../template.html'}).status_code == 404
        client.headers.pop('Authorization')
        assert client.get(route, params={'path': 'template.html'}).status_code == 401


def test_personal_fork_preserves_upstream_and_license_without_inheriting_status(setup):
    library, root = setup
    (root / 'SKILL.md').write_text('---\nname: reader\nlicense: MIT\n---\n# Original')
    (root / 'LICENSE').write_text('License fixture')
    original = library.install_local(root)
    with library.store.session() as db:
        db.execute("UPDATE skill_installations SET status='verified' WHERE version=?", (original['version'],))
        settings_before = list(db.execute('SELECT * FROM settings'))
    fork = library.fork_personal(original['version'], alias='my-reader')
    assert fork['category'] == 'personal' and fork['status'] == 'pending'
    assert fork['skill_id'] != original['skill_id'] and fork['digest'] == original['digest']
    assert fork['source']['upstream_version'] == original['version']
    assert fork['source']['license'] == 'MIT'
    assert library.read_file(fork['version'], 'LICENSE')[0] == b'License fixture'
    assert library.detail(original['version'])['category'] == 'external'
    assert library.fork_personal(original['version'], alias='my-reader')['already_installed']
    with library.store.session() as db:
        assert list(db.execute('SELECT * FROM settings')) == settings_before
        assert db.execute('SELECT parent FROM skill_versions WHERE id=?', (fork['version'],)).fetchone()[0] is None
    (root / 'SKILL.md').write_text('# Updated upstream')
    library.install_local(root)
    assert library.read_file(fork['version'], 'SKILL.md')[0].endswith(b'# Original')


@pytest.mark.parametrize('category', ['personal', 'builtin'])
def test_fork_cannot_copy_product_or_already_personal_identity(setup, category):
    library, root = setup
    original = library.install_local(root, personal=True)
    if category == 'builtin':
        with library.store.session() as db:
            db.execute("UPDATE skill_library SET category='builtin' WHERE id=?", (original['skill_id'],))
    with pytest.raises(StateConflict, match='仅用于'):
        library.fork_personal(original['version'], alias='copied')
    assert len(library.list()) == 1


@pytest.mark.parametrize('damage', ['content', 'missing'])
def test_corrupt_fork_source_does_not_create_new_identity(setup, damage):
    library, root = setup
    original = library.install_local(root)
    damage_skill_body(library, original, b'# bad' if damage == 'content' else None)
    with pytest.raises(StateConflict):
        library.fork_personal(original['version'], alias='copied')
    assert len(library.list()) == 1


def test_fork_api_requires_explicit_alias_and_does_not_reclassify(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    root = tmp_path / 'source'
    root.mkdir()
    (root / 'SKILL.md').write_text('# Original')
    with TestClient(create_app(tmp_path, inbox, 'secret')) as client:
        client.headers['Authorization'] = 'Bearer secret'
        original = client.post('/skill-library/local', json={'directory': str(root)}).json()
        route = '/skill-library/' + original['version'] + '/personal-fork'
        assert client.post(route, json={}).status_code == 422
        result = client.post(route, json={'alias': 'personal-copy'})
        assert result.status_code == 201 and result.json()['category'] == 'personal'
        assert client.get('/skill-library/' + original['version']).json()['category'] == 'external'
        client.headers.pop('Authorization')
        assert client.post(route, json={'alias': 'another'}).status_code == 401


def test_product_installer_seed_preserves_identity_and_refuses_ordinary_overwrite(tmp_path):
    library = SkillLibrary(Store(tmp_path / 'state.sqlite3'))
    first = library.seed_product_builtins()[0]
    second = library.seed_product_builtins()[0]
    assert first['version'] == second['version']
    assert second['already_installed']
    assert first['category'] == 'builtin' and first['status'] == 'pending'
    assert first['alias'] == 'skill-installer'
    original, _ = library.read_file(first['version'], 'SKILL.md')
    replacement = tmp_path / 'replacement'
    replacement.mkdir()
    (replacement / 'SKILL.md').write_text('# Override')
    with pytest.raises(StateConflict, match='别名'):
        library.install_local(replacement, alias='skill-installer')
    with pytest.raises(StateConflict, match='外部'):
        library.fork_personal(first['version'], alias='mine')
    assert library.read_file(first['version'], 'SKILL.md')[0] == original
    assert {item['alias'] for item in library.list()} == {'skill-installer', 'find-skills'}


def test_fixed_find_skills_bundle_keeps_provenance_and_license(tmp_path):
    from hashlib import sha256
    library = SkillLibrary(Store(tmp_path / 'state.sqlite3'))
    installer, discovery = library.seed_product_builtins()
    assert discovery['category'] == 'builtin' and discovery['status'] == 'pending'
    assert discovery['alias'] == 'find-skills'
    source = discovery['source']
    assert source['commit'] == '6de9f49a6025650df82d05dabae7a0a5c3f254ad'
    assert source['repository'] == 'vercel-labs/skills' and source['license'] == 'MIT'
    assert source['adapted'] is True
    original, _ = library.read_file(discovery['version'], 'upstream/SKILL.md')
    license_bytes, _ = library.read_file(discovery['version'], 'LICENSE')
    assert sha256(original).hexdigest() == source['upstream_sha256']
    assert sha256(license_bytes).hexdigest() == source['license_sha256']
    assert b'Copyright (c) 2026 Vercel, Inc.' in license_bytes
    assert {row['version'] for row in library.seed_product_builtins()} == {installer['version'], discovery['version']}
    with pytest.raises(StateConflict, match='外部'):
        library.fork_personal(discovery['version'], alias='discovery-copy')


def test_resources_use_frozen_bytes_and_cleanup_even_on_failure(setup):
    library, source = setup
    resources = source / 'references'
    resources.mkdir()
    (resources / 'guide.md').write_text('冻结的资料')
    item = library.install_local(source)
    (resources / 'guide.md').write_text('已变化的原目录')
    with pytest.raises(RuntimeError, match='trial failed'):
        with library.resource_snapshot(item['version']) as root:
            assert (root / 'references/guide.md').read_text() == '冻结的资料'
            assert (root / 'references/guide.md').stat().st_mode & 0o222 == 0
            assert library.detail(item['version'])['status'] == 'pending'
            raise RuntimeError('trial failed')
    assert not root.exists()
    assert (resources / 'guide.md').read_text() == '已变化的原目录'


def test_corrupt_resources_are_rejected_before_materialization(setup):
    library, source = setup
    item = library.install_local(source)
    damage_skill_body(library, item, b'# changed')
    with pytest.raises(StateConflict, match='哈希'):
        with library.resource_snapshot(item['version']):
            pytest.fail('must not expose corrupt snapshot')
    assert Path(item['skill_path']).read_bytes() == b'# changed'


def test_runtime_resource_cache_is_stable_and_corruption_is_not_silently_repaired(setup):
    library, source = setup
    item = library.install_local(source)
    with ThreadPoolExecutor(max_workers=2) as pool:
        snapshots = list(pool.map(lambda _: library.runtime_resources(item['version']), range(2)))
    assert snapshots[0] == snapshots[1]
    assert SkillLibrary(library.store).runtime_resources(item['version']) == snapshots[0]
    path = snapshots[0]['root'] / 'SKILL.md'
    path.chmod(0o600)
    path.write_text('unexpected change')
    with pytest.raises(StateConflict, match='哈希'):
        library.runtime_resources(item['version'])
    assert path.read_text() == 'unexpected change'


def test_runtime_resource_cache_does_not_follow_replaced_root(setup, tmp_path):
    library, source = setup
    item = library.install_local(source)
    outside = tmp_path / 'outside'
    outside.mkdir()
    root = Path(library.store.path).parent / 'skill-resources'
    root.rename(tmp_path / 'original-resources')
    root.symlink_to(outside, target_is_directory=True)
    with pytest.raises(StateConflict, match='符号链接'):
        library.runtime_resources(item['version'])
    assert list(outside.iterdir()) == []


def test_confirmation_api_requires_auth_explicit_confirmation_and_runtime_evidence(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    skill = tmp_path / 'reader'
    skill.mkdir()
    (skill / 'SKILL.md').write_text('# 读取')
    with TestClient(create_app(tmp_path, inbox, 'secret')) as client:
        client.headers['Authorization'] = 'Bearer secret'
        item = client.post('/skill-library/local', json={'directory': str(skill)}).json()
        url = '/skill-library/' + item['version'] + '/confirm-trial'
        body = {'task_id': 1, 'artifact_id': 1, 'note': '已核对', 'confirm': True}
        assert client.post(url, json=body | {'confirm': False}).status_code == 422
        assert client.post(url, json=body | {'status': 'verified'}).status_code == 422
        assert client.post(url, json=body).status_code == 409
        builtin = next(row for row in client.get('/skill-library').json()['items'] if row['category'] == 'builtin')
        assert client.post('/skill-library/' + builtin['version'] + '/confirm-trial', json=body).status_code == 409
        assert client.get('/skill-library/' + item['version']).json()['status'] == 'pending'
        del client.headers['Authorization']
        assert client.post(url, json=body).status_code == 401


def test_personal_rules_are_frozen_and_new_content_cannot_replace_them(setup, tmp_path):
    library, source = setup
    item = library.install_local(source, personal=True)
    rules = tmp_path / 'rules.md'
    rules.write_text('必须核对源码')
    first = library.attach_acceptance_rules(item['version'], rules)
    assert library.attach_acceptance_rules(item['version'], rules)['acceptance_rules'] == first['acceptance_rules']
    rules.write_text('放宽标准')
    with pytest.raises(StateConflict, match='不可覆盖'):
        library.attach_acceptance_rules(item['version'], rules)
    assert library.trial_document(item['version'])['acceptance_rules']['text'] == '必须核对源码'
    external = tmp_path / 'external'
    external.mkdir()
    (external / 'SKILL.md').write_text('# 外部')
    other = library.install_local(external)
    with pytest.raises(StateConflict, match='个人'):
        library.attach_acceptance_rules(other['version'], rules)


def test_uninstall_preserves_snapshots_and_history_and_requires_unbinding(setup):
    library, source = setup
    item = library.install_local(source)
    with library.store.session() as db:
        db.execute('INSERT INTO installed_skill_bindings VALUES (?,?,?)', ('project-digest', item['skill_id'], item['version']))
    with pytest.raises(StateConflict, match='绑定'):
        library.uninstall(item['version'])
    with library.store.session() as db:
        db.execute('DELETE FROM installed_skill_bindings')
    assert library.uninstall(item['version'])['changed']
    assert not library.uninstall(item['version'])['changed']
    assert library.list() == []
    assert library.list(include_removed=True)[0]['version'] == item['version']
    assert library.read_file(item['version'], 'SKILL.md')[0] == (source / 'SKILL.md').read_bytes()
    assert library.trial_document(item['version'])['id'] == item['version']  # 旧任务仍可核对冻结内容。
    with pytest.raises(StateConflict, match='卸载'):
        library.require_available(item['version'])
    with pytest.raises(StateConflict, match='卸载'):
        library.install_local(source)
    with pytest.raises(StateConflict, match='卸载'):
        library.bind('project', item['version'])
    builtin = library.seed_product_builtins()[0]
    with pytest.raises(StateConflict, match='内置'):
        library.uninstall(builtin['version'])


def test_uninstall_api_requires_auth_and_retains_queryable_history(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    source = tmp_path / 'skill-sources' / 'reader'
    source.mkdir(parents=True)
    (source / 'SKILL.md').write_text('# 原样')
    runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=tmp_path)
    with TestClient(create_app(tmp_path, inbox, 'secret', runner)) as client:
        client.headers['Authorization'] = 'Bearer secret'
        def runtime_reader():
            return [row for row in client.get('/runtime/skills').raise_for_status().json() if row['alias'] == 'reader']

        choice, = runtime_reader()
        assert choice['scope'] == 'local-source'
        item = client.post('/skill-library/local', json={'directory': str(source)}).raise_for_status().json()
        choice, = runtime_reader()
        assert choice['scope'] == 'installed' and choice['version'] == item['version']
        url = '/skill-library/' + item['version']
        del client.headers['Authorization']
        assert client.delete(url).status_code == 401
        client.headers['Authorization'] = 'Bearer secret'
        assert client.delete(url).json()['removed']
        assert not runtime_reader()
        assert client.get(url).json()['removed_at']
        assert all(row['version'] != item['version'] for row in client.get('/skill-library').json()['items'])
        assert any(row['version'] == item['version'] for row in client.get('/skill-library?include_removed=true').json()['items'])
        del client.headers['Authorization']
        assert client.post(url + '/restore').status_code == 401
        client.headers['Authorization'] = 'Bearer secret'
        restored = client.post(url + '/restore').json()
        assert restored['changed'] and restored['status'] == 'pending'
        assert restored['removed_at'] is None
        choice, = runtime_reader()
        assert choice['scope'] == 'installed' and choice['version'] == item['version']


def test_restore_validates_all_versions_and_preserves_pending_status(setup):
    library, source = setup
    first = library.install_local(source)
    (source / 'SKILL.md').write_text('# 第二版')
    second = library.install_local(source)
    library.uninstall(first['version'])
    restored = library.restore(first['version'])
    assert restored['changed'] and restored['removed_at'] is None
    assert restored['status'] == 'pending' and restored['review'] is None
    assert len(library.list()) == 2
    assert not library.restore(first['version'])['changed']
    assert library.bindings('project') == []
    library.uninstall(first['version'])
    damage_skill_body(library, second, None)
    with pytest.raises(StateConflict, match='清单'):
        library.restore(first['version'])
    assert library.list() == []
    assert library.detail(first['version'])['removed_at'] is not None


def test_restore_personal_rules_tampering_is_rejected(setup, tmp_path):
    library, source = setup
    item = library.install_local(source, personal=True)
    rules = tmp_path / 'rules.md'
    rules.write_text('原标准')
    library.attach_acceptance_rules(item['version'], rules)
    library.uninstall(item['version'])
    with library.store.session() as db:
        db.execute('UPDATE skill_acceptance_rules SET content=? WHERE version=?', (b'changed', item['version']))
    with pytest.raises(StateConflict, match='验收规则'):
        library.restore(item['version'])
    assert library.list() == []


def test_rollback_only_restores_verified_project_history_with_current_version_check(setup):
    library, source = setup
    first = library.install_local(source)
    (source / 'SKILL.md').write_text('# 第二版')
    second = library.install_local(source)
    # 合成验收记录用于工程状态回归，不代表真实版本通过。
    with library.store.session() as db:
        for item in (first, second):
            db.execute("UPDATE skill_installations SET status='verified' WHERE version=?", (item['version'],))
            db.execute("""INSERT INTO skill_installation_reviews(version,task_id,artifact_id,digest,criteria,note)
                VALUES (?,1,1,?,'合成标准','工程夹具')""", (item['version'], item['digest']))
    library.bind('项目甲', first['version'])
    with pytest.raises(StateConflict, match='从未'):
        library.rollback_binding('项目甲', second['version'], expected_version=first['version'])
    with pytest.raises(StateConflict, match='从未'):
        library.rollback_binding('项目乙', first['version'], expected_version=None)
    library.unbind('项目甲', first['version'])
    with pytest.raises(StateConflict, match='已变化'):
        library.rollback_binding('项目甲', first['version'], expected_version=first['version'])
    assert library.rollback_binding('项目甲', first['version'], expected_version=None)['changed']
    assert not library.rollback_binding('项目甲', first['version'], expected_version=first['version'])['changed']
    with library.store.session() as db:
        assert db.execute("SELECT count(*) FROM installed_skill_binding_history WHERE action='rollback'").fetchone()[0] == 1
    assert library.bindings('项目甲')[0]['version'] == first['version']
    assert library.bindings('项目乙') == []


def test_rollback_api_checks_authentication_history_and_current_version(tmp_path):
    source = tmp_path / 'reader'
    source.mkdir()
    (source / 'SKILL.md').write_text('# 合成测试流程')
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    library = SkillLibrary(Store(tmp_path / 'tickets.sqlite3'))
    item = library.install_local(source)
    # 合成状态只验证 API 边界，不作为模型质量证据。
    with library.store.session() as db:
        db.execute("UPDATE skill_installations SET status='verified' WHERE version=?", (item['version'],))
        db.execute("""INSERT INTO skill_installation_reviews(version,task_id,artifact_id,digest,criteria,note)
            VALUES (?,1,1,?,'合成标准','工程夹具')""", (item['version'], item['digest']))
    library.bind('项目甲', item['version'])
    library.unbind('项目甲', item['version'])
    body = {'project_key': '项目甲', 'version': item['version']}
    url = '/installed-skill-bindings/rollback'
    with TestClient(create_app(tmp_path, inbox, 'test-token')) as client:
        assert client.post(url, json=body).status_code == 401
        headers = {'Authorization': 'Bearer test-token'}
        assert client.post(url, headers=headers, json=body | {'expected_version': item['version']}).status_code == 409
        result = client.post(url, headers=headers, json=body).raise_for_status().json()
        assert result['changed']
        repeat = client.post(url, headers=headers, json=body | {'expected_version': item['version']})
        assert repeat.status_code == 200 and not repeat.json()['changed']
        assert client.post(url, headers=headers, json=body | {'project_key': '项目乙'}).status_code == 409
    assert library.bindings('项目甲')[0]['version'] == item['version']


def test_product_selection_is_distinct_from_business_verification_and_rejects_external(setup):
    library, source = setup
    installer, discovery = library.seed_product_builtins()
    selected = library.product_versions()
    assert {row['version'] for row in selected} == {installer['version'], discovery['version']}
    assert library.require_product_version(installer['version'])['category'] == 'builtin'
    assert library.detail(installer['version'])['review'] is None
    assert library.detail(installer['version'])['status'] == 'pending'
    external = library.install_local(source)
    with pytest.raises(StateConflict, match='产品交付'):
        library.require_product_version(external['version'])
    # 产品撤下某一入口不删除历史快照，也不影响既有任务的版本取证。
    with library.store.session() as db:
        db.execute('DELETE FROM skill_product_versions WHERE version=?', (installer['version'],))
    with pytest.raises(StateConflict, match='产品交付'):
        library.require_product_version(installer['version'])
    assert library.trial_document(installer['version'])['id'] == installer['version']


def test_first_binding_rejects_modified_frozen_personal_rules(setup, tmp_path):
    library, source = setup
    item = library.install_local(source, personal=True)
    rules = tmp_path / 'rules.md'
    rules.write_text('必须定位源码，不得杜撰')
    library.attach_acceptance_rules(item['version'], rules)
    with library.store.session() as db:
        # 仅制造已验工程夹具；不是实际验收或发布证据。
        db.execute("UPDATE skill_installations SET status='verified' WHERE version=?", (item['version'],))
        db.execute("""INSERT INTO skill_installation_reviews(version,task_id,artifact_id,digest,criteria,note)
            VALUES (?,1,1,?,'规则完整性','工程夹具')""", (item['version'], item['digest']))
        db.execute('UPDATE skill_acceptance_rules SET content=? WHERE version=?',
                   ('放宽标准'.encode(), item['version']))
    with pytest.raises(StateConflict, match='验收规则快照哈希'):
        library.bind('project', item['version'])
    assert library.bindings('project') == []
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM installed_skill_binding_history').fetchone()[0] == 0


def test_library_details_show_declared_dependencies_and_current_project_versions(setup):
    library, source = setup
    first = library.install_local(source)
    (source / 'SKILL.md').write_text('# 新版本')
    second = library.install_local(source)
    with library.store.session() as db:
        db.execute("UPDATE skill_installations SET status='verified' WHERE version=?", (first['version'],))
        db.execute("""INSERT INTO skill_installation_reviews(version,task_id,artifact_id,digest,criteria,note)
            VALUES (?,1,1,?,'工程核对','工程夹具')""", (first['version'], first['digest']))
    library.bind('project', first['version'])
    older, newer = library.detail(first['version']), library.detail(second['version'])
    assert older['metadata']['name'] == 'reader'
    assert 'declared_dependencies' in older
    assert older['project_bindings'] == newer['project_bindings']
    assert older['project_bindings'][0]['version'] == first['version']
    assert len(older['project_bindings'][0]['project_digest']) == 64
    assert newer['status'] == 'pending'
    library.unbind('project', first['version'])
    assert library.detail(first['version'])['project_bindings'] == []


def test_personal_revision_policy_is_project_scoped_and_survives_restart(setup):
    library, source = setup
    item = library.install_local(source, personal=True)
    version = item['version']
    initial = library.revision_policy('项目甲', version)
    assert initial['enabled'] is False and initial['revision'] == 0
    enabled = library.revision_policy('项目甲', version, enabled=True, expected_revision=0)
    assert enabled['enabled'] is True and enabled['scope'] == 'presentation_only'
    assert library.revision_policy('项目乙', version)['enabled'] is False
    assert library.bindings('项目甲') == []
    (source / 'SKILL.md').write_text('# 新版\n按主题解释。')
    newer = library.install_local(source, personal=True)
    assert SkillLibrary(library.store).revision_policy('项目甲', newer['version']) == enabled
    revoked = library.revision_policy('项目甲', newer['version'], enabled=False, expected_revision=1)
    assert revoked['revision'] == 2
    with pytest.raises(StateConflict, match='预授权已变化'):
        library.revision_policy('项目甲', version, enabled=True, expected_revision=1)
    assert library.revision_policy('项目甲', version) == revoked


def test_revision_policy_conflicting_writers_cannot_overwrite_revocation(setup):
    library, source = setup
    version = library.install_local(source, personal=True)['version']
    def update(enabled):
        try:
            return library.revision_policy('项目甲', version, enabled=enabled, expected_revision=0)
        except StateConflict:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(update, [True, False]))
    assert sum(result is not None for result in results) == 1
    current = library.revision_policy('项目甲', version)
    assert current['revision'] == 1
    library.revision_policy('项目甲', version, enabled=False, expected_revision=1)
    assert update(True) is None
    assert library.revision_policy('项目甲', version)['enabled'] is False


def test_unbinding_and_uninstalling_revoke_revision_policy(setup):
    from hashlib import sha256
    library, source = setup
    item = library.install_local(source, personal=True)
    version = item['version']
    library.revision_policy('项目甲', version, enabled=True, expected_revision=0)
    with library.store.session() as db:
        db.execute('INSERT INTO installed_skill_bindings VALUES (?,?,?)',
                   (sha256('项目甲'.encode()).hexdigest(), item['skill_id'], version))
    library.unbind('项目甲', version)
    assert library.revision_policy('项目甲', version)['enabled'] is False
    assert library.revision_policy('项目甲', version)['revision'] == 2
    library.revision_policy('项目乙', version, enabled=True, expected_revision=0)
    library.uninstall(version)
    assert library.revision_policy('项目乙', version)['enabled'] is False
    with pytest.raises(StateConflict, match='卸载'):
        library.revision_policy('项目乙', version, enabled=True, expected_revision=2)
    library.restore(version)
    assert library.revision_policy('项目乙', version)['enabled'] is False


def test_revision_policy_rejects_external_and_builtin_skills(setup):
    library, source = setup
    external = library.install_local(source)
    builtin = library.seed_product_builtins()[0]
    for item in (external, builtin):
        with pytest.raises(StateConflict, match='个人创建'):
            library.revision_policy('项目甲', item['version'], enabled=True, expected_revision=0)


def test_revision_policy_formal_api_checks_auth_revision_and_strict_types(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'SKILL.md').write_text('# 个人技能\n按主题解释。')
    with TestClient(create_app(tmp_path, inbox, 'test-token')) as client:
        auth = {'Authorization': 'Bearer test-token'}
        item = client.post('/skill-library/local', headers=auth, json={
            'directory': str(source), 'personal': True}).raise_for_status().json()
        route = f"/skill-library/{item['version']}/auto-revision-policy"
        body = {'project_key': '项目甲', 'enabled': True, 'expected_revision': 0}
        assert client.put(route, json=body).status_code == 401
        assert client.get(route, headers=auth, params={'project_key': '项目甲'}).json()['revision'] == 0
        assert client.put(route, headers=auth, json=body | {'enabled': 'true'}).status_code == 422
        enabled = client.put(route, headers=auth, json=body).raise_for_status().json()
        assert enabled['enabled'] is True and enabled['revision'] == 1
        assert client.put(route, headers=auth, json=body).status_code == 409
        revoked = client.put(route, headers=auth, json=body | {'enabled': False, 'expected_revision': 1}).json()
        assert revoked['enabled'] is False and revoked['revision'] == 2


def test_disable_before_first_binding_also_revokes_pre_authorization(setup):
    library, source = setup
    version = library.install_local(source, personal=True)['version']
    library.revision_policy('项目甲', version, enabled=True, expected_revision=0)
    assert library.unbind('项目甲', version)['changed'] is True
    assert library.revision_policy('项目甲', version)['enabled'] is False
    assert library.unbind('项目甲', version)['changed'] is False
    assert library.revision_policy('项目甲', version)['revision'] == 2


@pytest.mark.parametrize('layout', ['plain', 'git', 'nested-checkout', 'removed-source-directory'])
def test_bound_nested_skill_catalog_uses_the_project_discovery_boundary(setup, tmp_path, layout):
    library, _ = setup
    project = tmp_path / 'project'
    source = project / 'frontend' / '.claude' / 'skills' / 'reader'
    source.mkdir(parents=True)
    if layout in {'git', 'removed-source-directory'}:
        subprocess.run(['git', 'init', '-q', str(project)], check=True)
    if layout == 'nested-checkout':
        subprocess.run(['git', 'init', '-q', str(project / 'frontend')], check=True)
    (source / 'SKILL.md').write_text('# 前端核对流程', encoding='utf-8')
    alias = 'project-' + sha256(str(source).encode()).hexdigest()
    version = library.install_local(source, alias=alias)['version']
    library.bind(str(project), version)
    if layout == 'removed-source-directory':
        (project / 'frontend').rename(tmp_path / 'archived-frontend')

    catalog = library.model_catalog(str(project))
    if layout == 'nested-checkout':
        assert list(catalog) == [alias]
    else:
        item, = catalog.values()
        assert list(catalog) == ['frontend:reader']
        assert item['version'] == version
        assert item['description'] == '适用目录 frontend。# 前端核对流程'


def test_normal_installation_is_callable_without_quality_confirmation(setup):
    library, root = setup
    first = library.install_local(root, personal=True)
    assert library.require_callable(first['version'])['id'] == first['version']
    assert library.callable_versions() == [{'alias': first['alias'], 'version': first['version']}]
    library.bind('项目甲', first['version'])
    (root / 'SKILL.md').write_text('# 用户更新的流程')
    second = library.install_local(root, personal=True)
    assert library.callable_versions()[0]['version'] == second['version']
    assert library.callable_versions('项目甲')[0]['version'] == first['version']
    with pytest.raises(StateConflict, match='版本已变化'):
        library.bind('项目甲', second['version'])
    library.bind('项目甲', second['version'], expected_version=first['version'])
    assert library.require_binding('项目甲', second['version'])['id'] == second['version']
    assert library.detail(second['version'])['status'] == 'pending'
    assert library.detail(second['version'])['review'] is None
    library.rollback_binding('项目甲', first['version'], expected_version=second['version'])
    library.unbind('项目甲', first['version'])
    library.uninstall(first['version'])
    assert library.callable_versions() == []
    with pytest.raises(StateConflict, match='卸载'):
        library.require_callable(second['version'])


@pytest.mark.parametrize(('user_flag', 'model_flag', 'user_blocked', 'model_blocked'), [
    ('0', '1', True, True),
    ('"OFF"', '"YES"', True, True),
    ('"FaLsE"', '"TrUe"', True, True),
    ('"0"', '"1"', True, True),
    ('YeS', 'No', False, False),
    ('"unexpected"', '1.0', False, False),
    ('true', 'true', False, True),
    ('false', 'false', True, False),
])
def test_skill_invocation_flags_agree_for_source_and_installed_snapshot(
        setup, user_flag, model_flag, user_blocked, model_blocked):
    library, root = setup
    entry = root / 'SKILL.md'
    entry.write_text(f'---\nuser-invocable: {user_flag}\ndisable-model-invocation: {model_flag}\n---\n核对来源。\n')
    if user_blocked:
        with pytest.raises(StateConflict, match='关闭用户直接调用'):
            library.install_local(root, for_invocation=True)
    installed = library.install_local(root, for_invocation=not user_blocked)
    version = installed['version']
    project = '项目甲'
    library.bind(project, version)

    reopened = SkillLibrary(library.store)
    assert bool(reopened.callable_versions(project)) is not user_blocked
    assert bool(reopened.model_catalog(project)) is not model_blocked
    if user_blocked:
        with pytest.raises(StateConflict, match='关闭用户直接调用'):
            reopened.require_callable(version, project)
    else:
        assert reopened.require_callable(version, project)['id'] == version
    project_digest = sha256(project.encode()).hexdigest()
    if model_blocked:
        with pytest.raises(StateConflict, match='未授权模型调用'):
            reopened.model_document(project_digest, version)
    else:
        assert reopened.model_document(project_digest, version)['id'] == version
    assert Path(installed['skill_path']).read_bytes() == entry.read_bytes()


def test_named_skill_install_update_restore_and_rebuild(setup):
    library, source = setup
    original = library.install_local(source, alias='my-reader')
    named = Path(original['skill_path'])
    assert named == source.parent / 'skills/my-reader/SKILL.md'
    assert named.read_bytes() == (source / 'SKILL.md').read_bytes()
    old_resources = library.runtime_resources(original['version'])['root']
    (source / 'SKILL.md').write_text('# 更新版')
    update = library.install_local(source)
    assert Path(update['skill_path']) == named
    assert named.read_text() == '# 更新版'
    assert (old_resources / 'SKILL.md').read_bytes() != named.read_bytes()
    assert 'skill_path' not in library.detail(original['version'])
    named.parent.unlink()
    library.sync_named_paths()
    assert library.detail(update['version'])['skill_path'] == str(named)
    library.uninstall(update['version'])
    assert not named.parent.is_symlink()
    assert library.restore(update['version'])['skill_path'] == str(named)
    assert named.read_text() == '# 更新版'


def test_named_skill_install_preserves_existing_user_directory(setup):
    library, source = setup
    named = source.parent / 'skills/reader'
    named.mkdir(parents=True)
    (named / 'SKILL.md').write_text('# 原文件')
    with pytest.raises(StateConflict, match='已被其他文件占用'):
        library.install_local(source)
    assert library.list() == []
    assert (named / 'SKILL.md').read_text() == '# 原文件'


def damage_skill_body(library, item, content):
    path = Path(library.store.path).parent / 'skill-resources' / item['digest'] / 'SKILL.md'
    if content is None:
        path.unlink()
    else:
        path.chmod(0o600)
        path.write_bytes(content)


def test_legacy_sql_installation_moves_to_files_before_removing_rows(setup):
    from hashlib import sha256

    library, source = setup
    raw = (source / 'SKILL.md').read_bytes()
    item = library.install_local(source)
    version = item['version']
    damage_skill_body(library, item, None)
    Path(item['skill_path']).parent.resolve().rmdir()
    with library.store.session() as db:
        db.execute('INSERT INTO skill_package_files VALUES (?,?,?,?)', (version, 'SKILL.md', sha256(raw).hexdigest(), raw))
        db.execute('UPDATE skill_versions SET markdown=? WHERE id=?', (raw.decode(), version))
    reopened = SkillLibrary(library.store)
    reopened.sync_named_paths()
    assert Path(reopened.detail(version)['skill_path']).read_bytes() == raw
    assert reopened.trial_document(version)['markdown'].strip() == 'Read sources.'
    with library.store.session() as db:
        assert db.execute('SELECT count(*) FROM skill_package_files').fetchone()[0] == 0
        assert db.execute('SELECT markdown FROM skill_versions WHERE id=?', (version,)).fetchone()[0] == ''


@pytest.mark.parametrize('legacy', [False, True])
def test_model_catalog_uses_saved_first_line_without_reopening_package(setup, monkeypatch, legacy):
    library, root = setup
    (root / 'SKILL.md').write_text('---\nwhen_to_use: 核对资料时\n---\n\n# 核对资料\n仅在调用时读取。\n', encoding='utf-8')
    installed = library.install_local(root)
    version = installed['version']
    project = '项目甲'
    library.bind(project, version)
    if legacy:
        with library.store.session() as db:
            db.execute('ALTER TABLE skill_installations DROP COLUMN listing_fallback')
        assert SkillLibrary(library.store).model_catalog(project)['reader']['description'] == '# 核对资料 核对资料时'

    reopened = SkillLibrary(library.store)
    with monkeypatch.context() as patch:
        patch.setattr(reopened, '_disk_package', lambda _: pytest.fail('浏览目录时不应读取完整 Skill 包'))
        assert reopened.model_catalog(project)['reader']['description'] == '# 核对资料 核对资料时'

    entry = Path(library.store.path).parent / 'skill-resources' / installed['digest'] / 'SKILL.md'
    entry.chmod(0o600)
    entry.write_text('内容已变化', encoding='utf-8')
    with pytest.raises(StateConflict, match='Skill 包哈希不匹配'):
        reopened.require_binding(project, version)


@pytest.mark.parametrize('declared_name', ['name: "refused<name>"', 'name: Read Sources', 'name: null', 'name: 12'])
def test_discovery_supplies_install_alias_when_using_directory_fallback(setup, declared_name):
    library, root = setup
    source = root.parent / 'skill-sources' / 'folder-reader'
    source.mkdir(parents=True)
    (source / 'SKILL.md').write_text(f'---\n{declared_name}\n---\n# 核对入口', encoding='utf-8')

    item = next(item for item in library.discover_local_sources() if item['directory'] == str(source))
    assert item['alias'] == item['install_alias'] == source.name
    assert library.install_local(source, alias=item['install_alias'])['alias'] == source.name


@pytest.mark.parametrize('owner_invocable', [True, False])
def test_discovery_keeps_directory_command_when_another_skill_declares_it(setup, tmp_path, owner_invocable):
    library, _ = setup
    config = tmp_path / 'project' / '.claude' / 'skills'
    reader = config / 'staging-reader'
    owner = config / 'reader'
    reader.mkdir(parents=True)
    owner.mkdir()
    (reader / 'SKILL.md').write_text('---\nname: reader\n---\n核对预发资料。\n', encoding='utf-8')
    owner_entry = '核对资料。\n' if owner_invocable else '---\nuser-invocable: false\n---\n核对资料。\n'
    (owner / 'SKILL.md').write_text(owner_entry, encoding='utf-8')

    sources = library.discover_project_sources(str(config.parent.parent))

    by_directory = {Path(item['directory']).name: item for item in sources}
    assert by_directory['reader']['alias'] == 'reader'
    staging = by_directory['staging-reader']
    assert staging['alias'] == ('staging-reader' if owner_invocable else 'reader')
    assert staging.get('alternate_alias') == (None if owner_invocable else 'staging-reader')
    assert staging.get('install_alias') == ('staging-reader' if owner_invocable else None)


def test_model_only_install_does_not_block_discovered_manual_command(setup):
    library, root = setup
    (root / 'SKILL.md').write_text('---\nname: reader\nuser-invocable: false\n---\n仅供模型调用', encoding='utf-8')
    library.install_local(root)
    source = root.parent / 'skill-sources' / 'manual-reader'
    source.mkdir(parents=True)
    (source / 'SKILL.md').write_text('---\nname: reader\n---\n人工核对入口', encoding='utf-8')

    item = next(item for item in library.discover_local_sources() if item['directory'] == str(source))
    assert item['alias'] == 'reader'
    installed = library.install_local(source, alias=item.get('install_alias', item['alias']))
    assert installed['alias'] == 'manual-reader'
    assert library.invocation_metadata([installed['version']])[installed['version']]['alternate_alias'] == 'reader'
    assert library.callable_versions() == [{'alias': 'manual-reader', 'version': installed['version']}]


@pytest.mark.parametrize('scope', ['state', 'project'])
def test_double_registration_collision_preserves_manual_names(setup, tmp_path, scope):
    library, root = setup
    (root / 'SKILL.md').write_text('---\nuser-invocable: false\n---\n模型入口一', encoding='utf-8')
    declared_owner = library.install_local(root)['version']
    occupied = root.with_name('manual-reader')
    occupied.mkdir()
    (occupied / 'SKILL.md').write_text('---\nuser-invocable: false\n---\n模型入口二', encoding='utf-8')
    directory_owner = library.install_local(occupied)['version']
    project = tmp_path / 'project'
    sources = tmp_path / 'skill-sources' if scope == 'state' else project / '.claude' / 'skills'
    source = sources / 'manual-reader'
    source.mkdir(parents=True)
    (source / 'SKILL.md').write_text('---\nname: reader\n---\n人工入口', encoding='utf-8')

    discovered = (library.discover_local_sources() if scope == 'state'
                  else library.discover_project_sources(str(project)))
    item, = [entry for entry in discovered if entry['directory'] == str(source)]
    assert item['alias'] == 'reader' and item['alternate_alias'] == 'manual-reader'
    installed = library.install_local(source, alias=item.get('install_alias', item['alias']))
    metadata = SkillLibrary(library.store).invocation_metadata([installed['version']])[installed['version']]
    assert metadata['storage_alias'] == installed['alias']
    assert metadata['invocation_alias'] == 'reader'
    assert metadata['alternate_alias'] == 'manual-reader'
    assert library.callable_versions() == [{'alias': installed['alias'], 'version': installed['version']}]
    library.bind(str(project), installed['version'])
    assert library.model_catalog(str(project))['reader']['version'] == installed['version']
    library.bind(str(project), declared_owner)
    catalog = library.model_catalog(str(project))
    assert {name: item['version'] for name, item in catalog.items()} == {
        'reader': declared_owner, 'manual-reader': installed['version'],
    }
    library.bind(str(project), directory_owner)
    catalog = library.model_catalog(str(project))
    assert {name: item['version'] for name, item in catalog.items()} == {
        installed['alias']: installed['version'], 'reader': declared_owner, 'manual-reader': directory_owner,
    }
