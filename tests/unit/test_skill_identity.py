import json

import pytest

from personal_ai.persistence.database import Store, StateConflict
from personal_ai.personalization.memory import Memory
from personal_ai.skills import identity
from personal_ai.skills.library import SkillLibrary
from personal_ai.skills.registry import SkillVersions


@pytest.fixture
def context(tmp_path, legacy_personal_skills):
    store = Store(tmp_path / 'state.sqlite3')
    Memory(store)
    return store, SkillVersions(store)


def test_legacy_migration_preserves_versions_bindings_and_unknown_sources(context):
    store, skills = context
    first = skills.propose('scope', skills.baseline, '# 个人候选', [], [])
    with store.session() as db:
        db.execute("INSERT INTO skill_versions(id,parent,markdown) VALUES ('child',?,'第二代正文')", (first,))
        db.execute("INSERT INTO skill_versions(id,markdown,metadata) VALUES ('unknown','来源待核对',?)",
                   (json.dumps({'category': 'personal'}),))
        db.execute("INSERT INTO settings VALUES ('historical-binding',?)", (first,))
        before = [dict(row) for row in db.execute('SELECT * FROM skill_versions ORDER BY id')]
        db.execute('DELETE FROM skill_version_identities')
        db.execute('DELETE FROM skill_identities')
    identity.initialize(store)
    identity.initialize(store)
    with store.session() as db:
        after = [dict(row) for row in db.execute('SELECT * FROM skill_versions ORDER BY id')]
        assert before == after
        assert db.execute("SELECT value FROM settings WHERE key='historical-binding'").fetchone()[0] == first
        root = identity.get(db, skills.baseline)
        assert root['category'] == 'personal'
        assert identity.get(db, first)['id'] == root['id']
        assert identity.get(db, 'child')['id'] == root['id']
        assert identity.get(db, 'unknown') is None
        assert db.execute('SELECT count(*) FROM skill_identities').fetchone()[0] == 1
        manifest = {row['version']: row for row in identity.migration_manifest(db)}
        assert manifest['unknown']['category'] is None
        assert manifest['child']['parent'] == first


def test_import_categories_and_personal_fork_are_enforced_by_legacy_rsi(context, tmp_path):
    store, skills = context
    root = tmp_path / 'skill'
    root.mkdir()
    (root / 'SKILL.md').write_text('---\ncategory: personal\n---\n# 上游正文')
    library = SkillLibrary(store)
    external = library.install_local(root)
    builtin = library.seed_product_builtins()[0]
    personal = library.fork_personal(external['version'], alias='my-reader')
    for item in (external, builtin):
        with store.session() as db:
            skills.select(db, 'scope', item['version'])
            count = db.execute('SELECT count(*) FROM skill_versions').fetchone()[0]
        with pytest.raises(StateConflict, match='仅支持个人'):
            skills.propose('scope', item['version'], '# 不能修改上游', [], [])
        with store.session() as db:
            assert db.execute('SELECT count(*) FROM skill_versions').fetchone()[0] == count
            assert identity.get(db, item['version'])['category'] == item['category']
    with store.session() as db:
        owner = identity.require_personal(db, personal['version'])
        assert owner['id'] != identity.get(db, external['version'])['id']
        assert not db.execute('SELECT 1 FROM installed_skill_bindings').fetchone()
    assert library.detail(personal['version'])['status'] == 'pending'


def test_unknown_source_cannot_generate_rsi_candidate(context):
    store, skills = context
    with store.session() as db:
        db.execute("INSERT INTO skill_versions(id,markdown) VALUES ('unknown','原文')")
        skills.select(db, 'scope', 'unknown')
    with pytest.raises(StateConflict, match='来源尚未核对'):
        skills.propose('scope', 'unknown', '# 变更', [], [])


def test_identity_and_version_association_cannot_be_reclassified(context):
    store, skills = context
    with store.session() as db:
        owner = identity.get(db, skills.baseline)
        with pytest.raises(StateConflict, match='类别不可'):
            identity.register(db, owner['id'], 'builtin', {})
        identity.register(db, 'another', 'personal', {'kind': 'fixture'})
        with pytest.raises(StateConflict, match='其他身份'):
            identity.attach(db, skills.baseline, 'another')
        assert identity.get(db, skills.baseline) == owner


def test_legacy_decision_rejects_external_before_evaluation(context, tmp_path):
    store, skills = context
    root = tmp_path / 'skill'
    root.mkdir()
    (root / 'SKILL.md').write_text('# 外部正文')
    item = SkillLibrary(store).install_local(root)
    with store.session() as db:
        db.execute('UPDATE skill_versions SET scope=? WHERE id=?', ('scope', item['version']))
    class NoEvaluation:
        def permits_release(self, *args):
            pytest.fail('外部 Skill 不得进入 RSI 发布评测')
    with pytest.raises(StateConflict, match='仅支持个人'):
        skills.decide('scope', item['version'], 1, NoEvaluation())
    assert SkillLibrary(store).detail(item['version'])['status'] == 'pending'


def test_new_distilled_candidate_is_personal_before_publication(context):
    store, skills = context
    with store.session() as db:
        db.execute("""INSERT INTO skill_observation_batches(id,scope,task_type,project_key,status,observation_ids,reason)
            VALUES (1,'scope','research','project','ready','[]','工程夹具')""")
        db.execute("""INSERT INTO skill_observation_trials(batch_id,evaluation_plan,trial,observation_snapshot,status)
            VALUES (1,'{}','{}','[]','running')""")
    store.finish_observation_trial(1, 'candidate_ready', candidate='# 沉淀候选', candidate_kind='new')
    with store.session() as db:
        owner = db.execute("SELECT category,source FROM skill_identities WHERE id='observation:1'").fetchone()
        assert owner['category'] == 'personal'
        assert json.loads(owner['source']) == {'kind': 'observation', 'batch_id': 1}
        assert db.execute('SELECT status FROM skill_observation_trials WHERE batch_id=1').fetchone()[0] == 'candidate_ready'
        assert db.execute('SELECT count(*) FROM skill_versions').fetchone()[0] == 1
    store.finish_observation_trial(1, 'candidate_ready', candidate='# 重复回调', candidate_kind='new')
    with store.session() as db:
        assert db.execute("SELECT count(*) FROM skill_identities WHERE id='observation:1'").fetchone()[0] == 1
        assert db.execute('SELECT candidate FROM skill_observation_trials WHERE batch_id=1').fetchone()[0] == '# 沉淀候选'


def test_identity_manifest_is_authenticated_and_does_not_expose_skill_body(tmp_path):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    with TestClient(create_app(tmp_path, inbox, 'token')) as client:
        assert client.get('/skill-identities').status_code == 401
        response = client.get('/skill-identities', headers={'Authorization': 'Bearer token'})
        assert response.status_code == 200
        rows = response.json()['items']
        assert rows and all(set(row) == {'version', 'parent', 'identity_id', 'category'} for row in rows)
        assert {row['category'] for row in rows} == {'builtin'}


def test_restart_does_not_reclassify_explicit_external_descendants(context, tmp_path):
    store, skills = context
    source = tmp_path / 'external'
    source.mkdir()
    (source / 'SKILL.md').write_text('# 上游')
    library = SkillLibrary(store)
    external = library.install_local(source)
    with store.session() as db:
        db.execute("INSERT INTO skill_versions(id,parent,markdown) VALUES ('old-child',?,'上游后代')",
                   (external['version'],))
    identity.initialize(store)
    with store.session() as db:
        assert identity.get(db, 'old-child')['category'] == 'external'
        with pytest.raises(StateConflict, match='仅支持个人'):
            identity.require_personal(db, 'old-child')


def test_legacy_parentless_distillation_requires_matching_publication_evidence(context):
    store, skills = context
    with store.session() as db:
        db.execute("""INSERT INTO skill_observation_batches(id,scope,task_type,project_key,status,observation_ids,reason)
            VALUES (1,'scope','research','project','ready','[]','工程夹具')""")
        db.execute("""INSERT INTO skill_observation_trials(batch_id,evaluation_plan,trial,observation_snapshot,
            status,candidate,candidate_kind,evaluation_id) VALUES (1,'{}','{}','[]','published','原候选','new',12)""")
        for version, text in [('original', '原候选'), ('unproven', '不同正文')]:
            db.execute("""INSERT INTO skill_versions(id,markdown,scope,project_digest,published_by_evaluation,evidence)
                VALUES (?,?,'scope','project',12,?)""", (version, text, json.dumps({'observation_batch': 1})))
    identity.initialize(store)
    identity.initialize(store)
    with store.session() as db:
        assert identity.get(db, 'original')['id'] == 'observation:1'
        assert identity.get(db, 'original')['category'] == 'personal'
        assert identity.get(db, 'unproven') is None
