from io import BytesIO
import json
from http.client import IncompleteRead
from zipfile import ZipFile

import pytest

from personal_ai.persistence.database import StateConflict, Store
from personal_ai.skills import github
from personal_ai.skills.library import SkillLibrary


@pytest.fixture
def remote(monkeypatch):
    files = {'repo/skills/pdf/SKILL.md': '---\nname: pdf\ndescription: PDF tools\n---\nRead PDF.',
             'repo/skills/pdf/scripts/helper.py': 'raise AssertionError("do not run")',
             'repo/skills/docx/SKILL.md': '---\nname: docx\n---\nRead Word.',
             'repo/invalid/SKILL.md': '---\nunterminated'}

    def fetch(url, limit, *, direct, deadline):
        assert direct
        if '/commits/' in url:
            return {}, b'{"sha":"' + b'a' * 40 + b'"}'
        assert url.endswith('/zip/' + 'a' * 40)
        stream = BytesIO()
        with ZipFile(stream, 'w') as archive:
            for path, content in files.items():
                archive.writestr(path, content)
        return {}, stream.getvalue()

    monkeypatch.setattr(github, 'fetch_bytes', fetch)
    return files


def library(tmp_path, name='state'):
    state = tmp_path / name
    state.mkdir()
    return SkillLibrary(Store(state / 'db.sqlite3'), tmp_path / 'skills')


def test_github_selected_packages_are_shared_and_duplicate_install_is_idempotent(tmp_path, remote):
    dev = library(tmp_path)
    scan = dev.inspect_github('https://github.com/Owner/Repo')
    assert scan['skills'] == [{'name': 'docx', 'path': 'skills/docx'}, {'name': 'pdf', 'path': 'skills/pdf'}]
    with pytest.raises(StateConflict, match='docx.*pdf'):
        dev.install_github('owner/repo', 'unknown')
    assert not (tmp_path / 'skills').exists()
    first = dev.install_github('owner/repo', 'pdf', alias='documents')
    repo = tmp_path / 'skills/owner--repo'
    assert sorted(path.name for path in repo.iterdir()) == ['pdf', 'repository.json']
    assert (repo / 'pdf/scripts/helper.py').read_text() == remote['repo/skills/pdf/scripts/helper.py']
    assert dev.install_github('owner/repo', 'skills/pdf')['version'] == first['version']
    daily = library(tmp_path, 'daily')
    assert [item['alias'] for item in daily.callable_versions()] == ['documents']
    dev.install_github('owner/repo', 'docx')
    index = json.loads((repo / 'repository.json').read_text())
    assert {item['name'] for item in index['installed']} == {'pdf', 'docx'}
    assert len(daily.callable_versions()) == 2


def test_update_keeps_history_and_uninstall_hides_in_both_environments(tmp_path, remote):
    dev = library(tmp_path)
    first = dev.install_github('owner/repo', 'pdf')
    daily = library(tmp_path, 'daily')
    assert daily.callable_versions()
    remote['repo/skills/pdf/SKILL.md'] += '\nNew version.'
    with pytest.raises(StateConflict, match='别名'):
        dev.install_github('owner/repo', 'pdf', alias='different')
    directory = tmp_path / 'skills/owner--repo/pdf'
    assert 'New version' not in (directory / 'SKILL.md').read_text()
    updated = dev.install_github('owner/repo', 'pdf')
    assert first['version'] != updated['version']
    assert 'New version' in (directory / 'SKILL.md').read_text()
    dev.uninstall(updated['version'])
    assert not directory.exists() and not dev.callable_versions() and not daily.callable_versions()
    dev.restore(updated['version'])
    assert directory.is_dir() and daily.callable_versions()
    (directory / 'SKILL.md').write_text('Unverified local replacement')
    assert not dev.callable_versions()


def test_bad_archive_and_incomplete_download_leave_no_install(tmp_path, remote, monkeypatch):
    dev = library(tmp_path)
    remote['repo/../escape'] = 'bad'
    with pytest.raises(StateConflict, match='无效路径'):
        dev.install_github('owner/repo', 'pdf')

    def incomplete(*args, **kwargs):
        raise IncompleteRead(b'partial')

    monkeypatch.setattr(github, 'fetch_bytes', incomplete)
    with pytest.raises(StateConflict, match='IncompleteRead'):
        dev.install_github('owner/repo', 'pdf')
    assert not (tmp_path / 'skills').exists()


def test_repository_collision_and_flat_migration(tmp_path, remote):
    dev = library(tmp_path)
    root = tmp_path / 'skills'
    (root / 'owner--repo').mkdir(parents=True)
    (root / 'owner--repo/repository.json').write_text('{"repository":"other/repo"}')
    old = root / 'pdf'
    old.mkdir()
    (old / 'SKILL.md').write_text(remote['repo/skills/pdf/SKILL.md'])
    (old / 'provenance.json').write_text(json.dumps({'repository': 'owner/repo', 'path': 'skills/pdf',
                                                     'commit': 'a' * 40}))
    unknown = root / 'unknown'
    unknown.mkdir()
    (unknown / 'SKILL.md').write_text('Preserve local Skill.')
    versions = dev.callable_versions()
    assert {item['alias'] for item in versions} == {'pdf', 'unknown'}
    assert not old.exists() and unknown.is_dir()
    grouped, = root.glob('owner--repo--*')
    assert (grouped / 'pdf/SKILL.md').is_file()
    dev.install_github('owner/repo', 'docx')
    assert (grouped / 'docx/SKILL.md').is_file()


def test_flat_migration_preserves_database_version_alias_and_project_binding(tmp_path):
    from personal_ai.skills.package import read_package

    dev = library(tmp_path)
    directory = tmp_path / 'skills/pdf'
    directory.mkdir(parents=True)
    (directory / 'SKILL.md').write_text('---\nname: pdf\n---\nRead PDF.')
    package = read_package(directory)
    source = {'kind': 'github', 'repository': 'owner/repo', 'path': 'skills/pdf',
              'commit': 'a' * 40, 'content_sha256': package.digest}
    legacy = dev._register(package, source, 'old-locator', 'pdf', category='external', alias='my-pdf')
    dev.bind('project', legacy['version'])
    assert dev.callable_versions() == [{'version': legacy['version'], 'alias': 'my-pdf'}]
    assert dev.bindings('project')[0]['version'] == legacy['version']
    assert dev.detail(legacy['version'])['source']['install_path'] == 'owner--repo/pdf'
    assert (tmp_path / 'skills/owner--repo/pdf/SKILL.md').is_file()
    assert not directory.exists()
