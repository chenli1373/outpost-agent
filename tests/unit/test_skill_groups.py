from pathlib import Path
import pytest
from personal_ai.persistence.database import Store, StateConflict
from personal_ai.skills.library import SkillLibrary
from personal_ai.application.scheduled_skills import ScheduledSkills
from personal_ai.runtime.docker_sandbox import DockerSandbox


def library(tmp_path, state='a'):
    folder = tmp_path / state
    folder.mkdir(exist_ok=True)
    return SkillLibrary(Store(folder / 'db'), tmp_path / 'shared')


def package(path, name='brief'):
    path.mkdir(parents=True)
    (path / 'SKILL.md').write_text(f'---\nname: {name}\ndescription: 整理\n---\n立即整理。')
    (path / 'LICENSE').write_text('license')
    return path


def test_personal_copy_discover_confirm_and_pin(tmp_path):
    lib = library(tmp_path)
    original = package(tmp_path / 'original')
    entry = lib.install_local(original, personal=True)
    folder = tmp_path / 'shared/personal/brief'
    assert Path(entry['skill_path']) == folder / 'SKILL.md'
    assert (folder / 'LICENSE').read_text() == 'license'
    assert lib.invocation_metadata([entry['version']])[entry['version']]['category'] == 'personal'
    assert not any(item['alias']=='brief' for item in lib.discover_local_sources())
    other = library(tmp_path,'b')
    assert not other.callable_versions()
    item = next(i for i in other.discover_local_sources() if i['alias']=='brief')
    assert item['category']=='personal' and item['personal_source']
    confirmed = other.install_local(item['directory'], expected_entry_sha256=item['entry_sha256'])
    assert confirmed['category']=='personal' and confirmed['digest']==entry['digest']
    (original/'SKILL.md').write_text('---\nname: brief\n---\nNew')
    updated = lib.install_local(original,personal=True)
    assert updated['version']!=entry['version'] and updated['skill_id']==entry['skill_id']
    assert other.callable_versions()[0]['version']==confirmed['version']
    assert other.source_entry_updates([confirmed['version']])[confirmed['version']]['personal']
    (folder/'LICENSE').write_text('local changes')
    with pytest.raises(StateConflict): lib.install_local(original,personal=True)
    assert (folder/'LICENSE').read_text()=='local changes'


def test_fork_and_alias_conflict(tmp_path):
    lib=library(tmp_path)
    original=package(tmp_path/'original')
    entry=lib.install_local(original)
    with pytest.raises(StateConflict): lib.install_local(original,personal=True)
    fork=lib.fork_personal(entry['version'],alias='mine')
    assert fork['source']['upstream_version']==entry['version']
    assert (tmp_path/'shared/personal/mine/LICENSE').is_file()
    other=library(tmp_path,'b')
    item=next(i for i in other.discover_local_sources() if i.get('category')=='personal')
    assert item['alias']=='mine' and other.install_local(item['directory'])['alias']=='mine'
    (tmp_path/'shared/personal/mine/SKILL.md').write_text('New fork')
    assert lib.install_local(tmp_path/'shared/personal/mine')['source']['upstream_version']==entry['version']
    with pytest.raises(StateConflict): lib.install_local(package(tmp_path/'conflict'),personal=True)
    assert not (tmp_path/'shared/personal/brief').exists()


def test_legacy_personal_name_and_symlinks(tmp_path):
    lib=library(tmp_path)
    old=package(tmp_path/'shared/personal','personal')
    assert lib.callable_versions()[0]['alias']=='personal'
    with pytest.raises(StateConflict): lib.install_local(package(tmp_path/'one'),personal=True)
    old.rename(tmp_path/'elsewhere')
    old.symlink_to(tmp_path/'elsewhere')
    with pytest.raises(StateConflict): lib.install_local(tmp_path/'one',personal=True)
    assert not (old/'brief').exists()


def test_report_uses_one_personal_package(tmp_path):
    lib=library(tmp_path)
    skills=ScheduledSkills(lib,DockerSandbox.from_environment(state=tmp_path))
    binding=skills.install_template('github-star-tracker')
    assert skills.install_template('github-star-tracker')==binding
    assert (tmp_path/'shared/personal/github-star-tracker/scripts/schedule.cjs').is_file()
    assert len(lib.callable_versions())==1


def test_skill_headers_are_not_selectable_and_fit_small_windows():
    from personal_ai.interfaces.cli.terminal import Composer
    picker = Composer()
    picker.matches = [(f'$tool{i} ', 7, '介绍', group) for i, group in enumerate(
        ('个人技能', 'org/repo', 'org/repo', '产品内置'))]
    for height in range(1, 13):
        for picker.index in range(4):
            rows = picker.skill_popup_lines(48,height)
            assert len(rows) <= height
            assert any(row.plain.startswith(f'› tool{picker.index}') for row in rows)
    assert [row.plain.strip() for row in rows if row.style=='bold dim']==['个人技能','org/repo','产品内置']


def test_shared_personal_rule_versions(tmp_path):
    lib=library(tmp_path)
    source=package(tmp_path/'original')
    rules=tmp_path/'rules.md';rules.write_text('先核对状态')
    old=lib.install_local(source,personal=True,rules_path=rules)
    folder=tmp_path/'shared/personal/brief'
    other=library(tmp_path,'b')
    first=other.install_local(folder)
    assert other.trial_document(first['version'])['acceptance_rules']['text']=='先核对状态'
    rules.write_text('同时核对日期')
    new=lib.install_local(source,personal=True)
    assert old['version']!=new['version']
    with other.store.session() as db, pytest.raises(StateConflict):other.check_rule_source(db,first['version'])
    second=other.install_local(folder)
    assert other.trial_document(second['version'])['acceptance_rules']['text']=='同时核对日期'
    (source/'LICENSE').write_text('v2');rules.write_text('同时核对地点')
    third=lib.install_local(source,personal=True)
    assert lib.trial_document(third['version'])['acceptance_rules']['text']=='同时核对地点'
    assert library(tmp_path,'c').install_local(folder)['acceptance_rules']['digest']==third['acceptance_rules']['digest']
    rules.unlink();(source/'LICENSE').write_text('v3')
    with pytest.raises(StateConflict):lib.install_local(source,personal=True)
    assert (folder/'LICENSE').read_text()=='v2'


def test_refresh_across_install_roots(tmp_path):
    lib=library(tmp_path)
    source=package(tmp_path/'original')
    rules=tmp_path/'rules.md';rules.write_text('要求一')
    lib.install_local(source,personal=True,rules_path=rules)
    (source/'LICENSE').write_text('v2');rules.write_text('要求二')
    other=library(tmp_path,'b')
    other.install_local(source,personal=True,rules_path=rules)
    folder=tmp_path/'shared/personal/brief'
    (folder/'LICENSE').write_text('edited')
    with pytest.raises(StateConflict): library(tmp_path,'c').install_local(source,personal=True,rules_path=rules)
    assert (folder/'LICENSE').read_text()=='edited'


def test_original_rule_refresh_after_new_state(tmp_path):
    source=package(tmp_path/'original')
    rules=tmp_path/'rules.md';rules.write_text('要求一')
    library(tmp_path).install_local(source,personal=True,rules_path=rules)
    rules.write_text('要求二')
    lib=library(tmp_path,'b')
    second=lib.install_local(source,personal=True)
    assert lib.trial_document(second['version'])['acceptance_rules']['text']=='要求二'
    rules.write_text('要求三')
    assert lib.source_entry_updates([second['version']])[second['version']]['rules_changed']
    (source/'LICENSE').write_text('v2')
    new=library(tmp_path,'c')
    third=new.install_local(source,personal=True)
    assert new.trial_document(third['version'])['acceptance_rules']['text']=='要求三'


def test_changed_rule_link_cannot_select_another_file(tmp_path):
    import json
    source=package(tmp_path/'original')
    rules=tmp_path/'rules.md';rules.write_text('要求一')
    lib=library(tmp_path)
    lib.install_local(source,personal=True,rules_path=rules)
    record=lib.install_directory.rule_file('brief')
    data=json.loads(record.read_text());data['rules_path']=str(source/'LICENSE');record.write_text(json.dumps(data))
    with pytest.raises(StateConflict,match='路径已变化'):
        library(tmp_path,'b').install_local(source,personal=True)
