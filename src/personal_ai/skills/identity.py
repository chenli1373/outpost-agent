"""Skill 维护身份独立于正文、版本及发布状态。"""

import json

from ..persistence.database import StateConflict


LEGACY_PERSONAL_ROOTS = ('technical-research-v1', 'project-weekly-v1')


def register(db, identity, category, source):
    row = db.execute('SELECT category FROM skill_identities WHERE id=?', (identity,)).fetchone()
    if row is not None:
        if row['category'] != category:
            raise StateConflict('Skill 身份类别不可原地修改；请创建独立个人分支')
        return
    db.execute('INSERT INTO skill_identities(id,category,source) VALUES (?,?,?)',
               (identity, category, json.dumps(source, ensure_ascii=False)))


def attach(db, version, identity):
    row = db.execute('SELECT identity_id FROM skill_version_identities WHERE version=?', (version,)).fetchone()
    if row is not None and row['identity_id'] != identity:
        raise StateConflict('Skill 版本已属于其他身份，不能重新归类')
    db.execute('INSERT OR IGNORE INTO skill_version_identities(version,identity_id) VALUES (?,?)', (version, identity))


def get(db, version):
    row = db.execute('''SELECT i.id,i.category,i.source FROM skill_version_identities v
        JOIN skill_identities i ON i.id=v.identity_id WHERE v.version=?''', (version,)).fetchone()
    return dict(row) | {'source': json.loads(row['source'])} if row else None


def require_personal(db, version):
    identity = get(db, version)
    if identity is None:
        raise StateConflict('Skill 来源尚未核对，不能自动修订或发布')
    if identity['category'] != 'personal':
        raise StateConflict('Skill RSI 仅支持个人创建身份；外部或内置 Skill 不可自动修订发布')
    return identity


def inherit_personal(db, version, parent):
    identity = require_personal(db, parent)
    attach(db, version, identity['id'])


def initialize(store):
    with store.session() as db:
        db.executescript('''
            CREATE TABLE IF NOT EXISTS skill_identities (
                id TEXT PRIMARY KEY,
                category TEXT NOT NULL CHECK(category IN ('builtin','external','personal')),
                source TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS skill_version_identities (
                version TEXT PRIMARY KEY REFERENCES skill_versions(id),
                identity_id TEXT NOT NULL REFERENCES skill_identities(id)
            );
        ''')
        db.execute('BEGIN IMMEDIATE')
        tables = {row['name'] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        # 旧安装记录的受控类别先迁移，绝不从 SKILL.md 自称身份推断。
        if 'skill_installations' in tables:
            for row in db.execute('''SELECT v.version,l.id,l.category,l.source_kind,l.source_locator
                FROM skill_installations v JOIN skill_library l ON l.id=v.skill_id'''):
                register(db, row['id'], row['category'], {'kind': row['source_kind'], 'locator': row['source_locator']})
                attach(db, row['version'], row['id'])
        for root in LEGACY_PERSONAL_ROOTS:
            if db.execute('SELECT 1 FROM skill_versions WHERE id=? AND parent IS NULL', (root,)).fetchone():
                identity = 'legacy:' + root
                register(db, identity, 'personal', {'kind': 'confirmed_legacy_personal', 'root': root})
                attach(db, root, identity)
        if 'skill_observation_trials' in tables:
            for row in db.execute("""SELECT batch_id FROM skill_observation_trials
                    WHERE candidate IS NOT NULL AND candidate_kind='new'"""):
                register(db, f"observation:{row['batch_id']}", 'personal',
                         {'kind': 'observation', 'batch_id': row['batch_id']})
            # 已发布的新能力可能没有父版本，须用正式批次及实际候选证据关联。
            for row in db.execute("""SELECT v.id,t.batch_id FROM skill_versions v
                JOIN skill_observation_trials t ON t.batch_id=CASE WHEN json_valid(v.evidence)
                    THEN json_extract(v.evidence,'$.observation_batch') END
                JOIN skill_observation_batches b ON b.id=t.batch_id
                WHERE t.candidate_kind='new' AND t.status='published'
                    AND v.published_by_evaluation=t.evaluation_id AND v.markdown=t.candidate
                    AND v.scope=b.scope AND COALESCE(v.project_digest,'')=b.project_key"""):
                attach(db, row['id'], f"observation:{row['batch_id']}")
        # 只沿已知身份的父子关系传播；孤立版本和循环不会被猜成个人来源。
        while True:
            rows = db.execute('''SELECT v.id,p.identity_id FROM skill_versions v
                JOIN skill_version_identities p ON p.version=v.parent
                LEFT JOIN skill_version_identities own ON own.version=v.id
                WHERE own.version IS NULL''').fetchall()
            if not rows:
                break
            db.executemany('INSERT INTO skill_version_identities(version,identity_id) VALUES (?,?)',
                           [(row['id'], row['identity_id']) for row in rows])


def migration_manifest(db):
    return [dict(row) for row in db.execute('''SELECT v.id AS version,v.parent,m.identity_id,i.category
        FROM skill_versions v LEFT JOIN skill_version_identities m ON m.version=v.id
        LEFT JOIN skill_identities i ON i.id=m.identity_id ORDER BY v.rowid''')]
