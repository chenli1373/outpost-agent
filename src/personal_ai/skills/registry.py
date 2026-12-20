from difflib import unified_diff
from hashlib import sha256
import json
from uuid import uuid4

from ..persistence.database import StateConflict
from ..capabilities import ToolRegistry
from . import identity
from .personal_rules import DEFAULT_RULES
from .loader import SkillFormatError, parse, validate_dependency_snapshot

BASELINE = 'technical-research-v1'
WEEKLY = 'project-weekly-v1'


def initialize_version_tables(store):
    with store.session() as db:
        db.executescript('''
            CREATE TABLE IF NOT EXISTS skill_versions (
                id TEXT PRIMARY KEY,
                markdown TEXT NOT NULL,
                metadata TEXT NOT NULL DEFAULT '{}',
                dependencies TEXT NOT NULL DEFAULT '{}',
                scope TEXT,
                project_digest TEXT,
                parent TEXT REFERENCES skill_versions(id),
                evidence TEXT NOT NULL DEFAULT '[]',
                published_by_evaluation INTEGER,
                rejected INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS workflow_skill_rules (
                version TEXT PRIMARY KEY REFERENCES skill_versions(id) ON DELETE CASCADE,
                content BLOB NOT NULL, digest TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS skill_memory_dependencies (
                version TEXT NOT NULL REFERENCES skill_versions(id),
                memory INTEGER NOT NULL REFERENCES memories(id),
                PRIMARY KEY(version, memory)
            );
        ''')
        columns = {row['name'] for row in db.execute('PRAGMA table_info(skill_versions)')}
        if 'project_digest' not in columns:
            db.execute('ALTER TABLE skill_versions ADD COLUMN project_digest TEXT')
        if 'metadata' not in columns:
            db.execute("ALTER TABLE skill_versions ADD COLUMN metadata TEXT NOT NULL DEFAULT '{}' ")
        if 'dependencies' not in columns:
            db.execute("ALTER TABLE skill_versions ADD COLUMN dependencies TEXT NOT NULL DEFAULT '{}' ")
        for row in db.execute('SELECT id,metadata,dependencies FROM skill_versions'):
            if row['dependencies'] not in (None, '', '{}'):
                continue
            metadata = json.loads(row['metadata'] or '{}')
            document_dependencies = parse(
                '---\n' + json.dumps({'dependencies': metadata.get('dependencies', {})})
                + '\n---\n'
            ).dependencies
            db.execute('UPDATE skill_versions SET dependencies=? WHERE id=?',
                       (json.dumps(document_dependencies, ensure_ascii=False), row['id']))

        # 一次性改写早期以项目原文为键的绑定。当前摘要键优先，运行时只读一种格式。
        for key, version in db.execute("SELECT key,value FROM settings WHERE key GLOB 'project_skill:*'").fetchall():
            baseline, scope, project = json.loads(key.partition(':')[2])
            digest = sha256(project.encode()).hexdigest()
            current = 'project_skill_digest:' + json.dumps([baseline, scope, digest])
            db.execute('INSERT OR IGNORE INTO settings VALUES (?,?)', (current, version))
            db.execute('DELETE FROM settings WHERE key=?', (key,))
    identity.initialize(store)


def _bind_workflow_rules(db, version, parent):
    rules = db.execute('SELECT content,digest FROM workflow_skill_rules WHERE version=?', (parent,)).fetchone()
    content, digest = rules or DEFAULT_RULES[1:]
    if sha256(content).hexdigest() != digest:
        raise StateConflict('个人技能验收规则快照已变化')
    db.execute('INSERT INTO workflow_skill_rules VALUES (?,?,?)', (version, content, digest))


class SkillVersions:
    def __init__(self, store, baseline=BASELINE, capability_registry=None):
        self.store = store
        self.baseline = baseline
        self.capability_registry = capability_registry or ToolRegistry()
        self.setting = 'active_research_skill:' if baseline == BASELINE else 'active_weekly_skill:'
        initialize_version_tables(store)

    @staticmethod
    def needs_review(db, version):
        from ..personalization.memory import Memory

        rows = db.execute("""SELECT m.key,m.scope,m.source_ticket,m.source_batch,
            (m.id IS NULL OR m.status!='confirmed' OR m.expires_at<=unixepoch()) AS inactive
            FROM skill_memory_dependencies d LEFT JOIN memories m ON m.id=d.memory
            WHERE d.version=?""", (version,))
        reports, invalid_batches = {}, set()
        return any(row['inactive'] or not Memory.source_current(db, row, reports, invalid_batches)
                   for row in rows)

    def active(self, db, scope):
        row = db.execute('SELECT value FROM settings JOIN skill_versions ON id=value WHERE key=? AND (scope IS NULL OR scope=?)', (self.setting + scope, scope)).fetchone()
        if row and not self.needs_review(db, row[0]):
            return row[0]
        return self.baseline if db.execute('SELECT 1 FROM skill_versions WHERE id=? AND (scope IS NULL OR scope=?)', (self.baseline, scope)).fetchone() else None

    def current(self, scope):
        with self.store.session() as db:
            return self.active(db, scope)

    def initialize_personal(self, scope, markdown):
        """只登记首份纯文本个人工作流；不授权模型、不启用收件或覆盖已发布版本。"""
        if not markdown.strip() or '\x00' in markdown or len(markdown.encode()) > 65536:
            raise StateConflict('请提供非空的工作流正文，最多 64 KiB。')
        try:
            document = parse(markdown)
        except SkillFormatError as error:
            raise StateConflict(str(error)) from error
        if document.markdown != markdown:
            raise StateConflict('这里只登记纯文本说明，含资源、工具或元数据的 Skill 请通过技能库安装。')
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM skill_versions WHERE id=?', (self.baseline,)).fetchone() or db.execute(
                    'SELECT 1 FROM settings WHERE key=?', (self.setting + scope,)).fetchone():
                raise StateConflict('已登记个人工作流。更改现有流程需要提交修订并验收。')
            db.execute('INSERT INTO skill_versions(id,markdown,scope) VALUES (?,?,?)', (self.baseline, markdown, scope))
            owner = 'workflow:' + uuid4().hex
            identity.register(db, owner, 'personal', {'kind': 'user_workflow', 'scope': scope})
            identity.attach(db, self.baseline, owner)
            _bind_workflow_rules(db, self.baseline, None)
        return {'version': self.baseline, 'digest': sha256(markdown.encode()).hexdigest()}

    def require_current(self, scope):
        version = self.current(scope)
        if version is None:
            raise StateConflict('当前工作流没有个人 Skill；请先登记个人工作流，或使用普通 Runtime 对话')
        return version

    @staticmethod
    def read(db, version):
        row = db.execute('SELECT * FROM skill_versions WHERE id=?', (version,)).fetchone()
        if row is None:
            raise KeyError(version)
        return dict(row)

    def get(self, version):
        with self.store.session() as db:
            item = self.read(db, version)
            item['identity'] = identity.get(db, version)
            rules = db.execute('SELECT content,digest FROM workflow_skill_rules WHERE version=?', (version,)).fetchone()
            if rules:
                if sha256(rules['content']).hexdigest() != rules['digest']:
                    raise StateConflict('个人技能验收规则快照已变化')
                item['acceptance_rules'] = {'text': rules['content'].decode(), 'digest': rules['digest']}
            item['metadata'] = json.loads(item.get('metadata') or '{}')
            item['dependencies'] = json.loads(item.get('dependencies') or '{}')
            evidence = json.loads(item['evidence'])
            item['evidence_group'] = evidence if isinstance(evidence, dict) else None
            item['evidence'] = ([entry['ticket_id'] for entry in evidence['feedback']]
                                if item['evidence_group'] else evidence)
            item['memory_ids'] = [row[0] for row in db.execute(
                'SELECT memory FROM skill_memory_dependencies WHERE version=? ORDER BY memory', (version,))]
            item['needs_review'] = self.needs_review(db, version)
            if item['parent']:
                old = self.read(db, item['parent'])['markdown']
                item['diff'] = '\n'.join(unified_diff(old.splitlines(), item['markdown'].splitlines(),
                                                      item['parent'], version, lineterm=''))
            return item

    def list(self, scope):
        with self.store.session() as db:
            configured = db.execute('SELECT value FROM settings WHERE key=?',
                                    (self.setting + scope,)).fetchone()
            return {'active': self.active(db, scope), 'selected': configured[0] if configured else self.active(db, scope), 'items': [
                dict(row) | {'needs_review': self.needs_review(db, row['id'])} for row in db.execute('''
                    SELECT id,parent,published_by_evaluation,rejected FROM skill_versions
                    WHERE (id=? AND scope IS NULL) OR (scope=? AND project_digest IS NULL) ORDER BY rowid''', (self.baseline, scope))]}

    def propose(self, scope, parent, markdown, evidence, memory_ids, *, repair_id=None):
        version = self.baseline.removesuffix('v1') + uuid4().hex
        try:
            document = parse(markdown)
            validate_dependency_snapshot(document.dependencies, self.capability_registry)
        except SkillFormatError as error:
            raise StateConflict(str(error)) from error
        if repair_id is not None and document.markdown != markdown:
            raise StateConflict('Skill repair candidates may only edit the Markdown body')
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            if self.active(db, scope) != parent:
                raise StateConflict('Active Skill changed while drafting the candidate')
            identity.require_personal(db, parent)
            parent_item = self.read(db, parent)
            if document.markdown.strip() == parent_item['markdown'].strip():
                raise StateConflict('Candidate must differ from its baseline')
            metadata, dependencies = (parent_item['metadata'], parent_item['dependencies']) if repair_id is not None else (
                json.dumps(document.metadata, ensure_ascii=False), json.dumps(document.dependencies, ensure_ascii=False))
            db.execute('''INSERT INTO skill_versions(
                            id,markdown,metadata,dependencies,scope,parent,evidence)
                          VALUES (?,?,?,?,?,?,?)''',
                       (version, document.markdown, metadata, dependencies, scope, parent, json.dumps(evidence)))
            identity.inherit_personal(db, version, parent)
            _bind_workflow_rules(db, version, parent)
            db.execute('''INSERT INTO skill_memory_dependencies(version,memory)
                          SELECT ?,memory FROM skill_memory_dependencies WHERE version=?''', (version, parent))
            db.executemany('INSERT OR IGNORE INTO skill_memory_dependencies VALUES (?,?)',
                           [(version, memory) for memory in memory_ids])
            if self.needs_review(db, version):
                raise StateConflict('A memory this candidate depends on is no longer confirmed')
            if repair_id is not None:
                self.store.finish_repair(repair_id, 'succeeded', candidate_version=version, db=db)
        return version

    def select(self, db, scope, version):
        db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (self.setting + scope, version))

    def require_approved(self, db, scope, version, project_digest=None):
        item = self.read(db, version)
        evidence = json.loads(item['evidence'])
        auto_revision = evidence.get('auto_revision') if isinstance(evidence, dict) else None
        if (item['scope'] not in (None, scope) or item['rejected'] or self.needs_review(db, version)
                or (item['project_digest'] is not None and item['project_digest'] != project_digest)
                or (version != self.baseline and
                    (item['scope'] != scope or (item['published_by_evaluation'] is None and auto_revision is None)))):
            raise StateConflict('需要该作用域内已发布且依赖有效的 Skill 版本')

    def _project_setting(self, scope, project_digest):
        return 'project_skill_digest:' + json.dumps([self.baseline, scope, project_digest])

    def _project_binding(self, db, scope, project_key):
        digest = sha256(project_key.encode()).hexdigest()
        current = db.execute('SELECT value FROM settings WHERE key=?',
                             (self._project_setting(scope, digest),)).fetchone()
        return current[0] if current else None

    def project_binding(self, scope, project_key):
        with self.store.session() as db:
            return self._project_binding(db, scope, project_key)

    def set_project_binding(self, scope, project_key, version):
        digest = sha256(project_key.encode()).hexdigest()
        key = self._project_setting(scope, digest)
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            if version is None:
                db.execute('DELETE FROM settings WHERE key=?', (key,))
            else:
                self.require_approved(db, scope, version, digest)
                db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, version))

    def transfer_source(self, db, scope, target_digest, version, evaluations):
        item = self.read(db, version)
        source = item['project_digest']
        group = json.loads(item['evidence'])
        batch_id = group.get('observation_batch') if isinstance(group, dict) else None
        if not source or not target_digest or source == target_digest or batch_id is None:
            raise StateConflict('跨项目复用需要另一项目经观察流程发布的 Skill')
        self.require_approved(db, scope, version, source)
        trial = db.execute("""SELECT t.status,t.evaluation_plan FROM skill_observation_trials t
            JOIN skill_observation_batches b ON b.id=t.batch_id
            WHERE t.batch_id=? AND b.scope=? AND b.project_key=? AND t.evaluation_id=?""",
                           (batch_id, scope, source, item['published_by_evaluation'])).fetchone()
        if trial is None or trial['status'] != 'published':
            raise StateConflict('来源 Skill 缺少对应的发布记录')
        plan = json.loads(trial['evaluation_plan'])
        parent = plan['baseline_version']
        baseline = self.read(db, parent)['markdown'] if parent else ''
        if not evaluations.permits_release(db, item['published_by_evaluation'],
                                           parent or 'default_workflow', f'observation-batch:{batch_id}', plan,
                                           baseline, item['markdown']):
            raise StateConflict('来源 Skill 缺少通过发布门槛的独立盲评')
        self.store.require_observation_sources(batch_id, db=db)
        evaluations.check_observation_holdouts(db, batch_id)
        metadata = {'version': version, 'project_digest': source, 'batch_id': batch_id,
                    'evaluation_id': item['published_by_evaluation'],
                    'digest': sha256(item['markdown'].encode()).hexdigest()}
        return metadata, item['markdown']

    def observation_baseline(self, db, scope, project_digest, plan):
        bound = None
        if project_digest:
            current = db.execute('SELECT value FROM settings WHERE key=?',
                                 (self._project_setting(scope, project_digest),)).fetchone()
            if current:
                bound = current[0]
        parent = plan['baseline_version']
        if parent is None:
            if 'runtime_persona' not in plan:
                raise StateConflict('评测缺少冻结的普通对话基线')
            if not project_digest or bound is not None:
                raise StateConflict('项目已绑定 Skill，须按当前项目基线重新评估')
            markdown = ''
        else:
            if parent != (bound or self.active(db, scope)):
                raise StateConflict('项目当前基线与冻结版本不一致')
            self.require_approved(db, scope, parent, project_digest)
            if plan.get('change_kind') == 'revision':
                identity.require_personal(db, parent)
            markdown = self.read(db, parent)['markdown']
        if sha256(markdown.encode()).hexdigest() != plan['baseline_digest']:
            raise StateConflict('冻结的 Skill 基线已变化')
        return markdown

    def approve_observation(self, scope, project_key, batch_id, evaluation_id, evaluations):
        project_digest = sha256(project_key.encode()).hexdigest() if project_key else None
        version = self.baseline.removesuffix('v1') + uuid4().hex
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("""SELECT t.evaluation_plan,t.candidate,t.evaluation_id,t.status,t.candidate_kind,b.task_type
                FROM skill_observation_trials t JOIN skill_observation_batches b ON b.id=t.batch_id
                WHERE b.id=? AND b.scope=? AND b.project_key=?""", (batch_id, scope, project_digest or '')).fetchone()
            if row is None:
                raise KeyError(batch_id)
            if row['status'] != 'evaluating' or row['evaluation_id'] != evaluation_id:
                raise StateConflict('批次没有对应的待审批盲评')
            self.store.require_observation_sources(batch_id, db=db)
            evaluations.check_observation_holdouts(db, batch_id)
            plan = json.loads(row['evaluation_plan'])
            if reference := plan.get('transfer_source'):
                current, _ = self.transfer_source(db, scope, project_digest, reference['version'], evaluations)
                if current != reference:
                    raise StateConflict('冻结的来源 Skill 证据已变化')
            parent = plan['baseline_version']
            baseline = self.observation_baseline(db, scope, project_digest, plan)
            document = parse(row['candidate'])
            if document.markdown != row['candidate'] or not evaluations.permits_release(
                    db, evaluation_id, parent or 'default_workflow', f'observation-batch:{batch_id}',
                    plan, baseline, document.markdown):
                raise StateConflict('发布需要基线和候选正文一致的完整盲评及实质返工改善')
            kind = row['candidate_kind'] or plan['change_kind']
            if kind == 'revision':
                identity.require_personal(db, parent)
                predecessor = self.read(db, parent)
                metadata, dependencies = predecessor['metadata'], predecessor['dependencies']
            else:
                metadata = json.dumps(document.metadata, ensure_ascii=False)
                dependencies = json.dumps(document.dependencies, ensure_ascii=False)
            validate_dependency_snapshot(json.loads(dependencies), self.capability_registry)
            db.execute("""INSERT INTO skill_versions(id,markdown,scope,project_digest,parent,metadata,
                          dependencies,evidence,published_by_evaluation) VALUES (?,?,?,?,?,?,?,?,?)""",
                       (version, document.markdown, scope, project_digest, parent, metadata, dependencies,
                        json.dumps({'feedback': [], 'observation_batch': batch_id, 'trial_manifest': plan}), evaluation_id))
            if kind == 'revision':
                identity.inherit_personal(db, version, parent)
            else:
                owner = f'observation:{batch_id}'
                identity.register(db, owner, 'personal', {'kind': 'observation', 'batch_id': batch_id})
                identity.attach(db, version, owner)
            _bind_workflow_rules(db, version, parent)
            if kind == 'revision':
                db.execute("""INSERT INTO skill_memory_dependencies(version,memory)
                              SELECT ?,memory FROM skill_memory_dependencies WHERE version=?""", (version, parent))
            if project_digest:
                db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (self._project_setting(scope, project_digest), version))
            else:
                self.select(db, scope, version)
            db.execute("UPDATE skill_observation_trials SET status='published' WHERE batch_id=?", (batch_id,))
            self.store.refresh_observation_batch(db, scope, row['task_type'], project_digest or '')
        return self.get(version)

    def rollback(self, scope, version):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            item = self.read(db, version)
            if (item['scope'] not in (None, scope) or version != self.baseline and (item['scope'] != scope or item['published_by_evaluation'] is None or item['project_digest'] is not None)
                    or self.needs_review(db, version)):
                raise StateConflict('Rollback requires a published Skill with valid memory dependencies')
            self.select(db, scope, version)

    def decide(self, scope, version, evaluation_id, evaluations):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            item = self.read(db, version)
            if item['scope'] != scope or item['rejected'] or item['published_by_evaluation'] is not None:
                raise StateConflict('Only an undecided candidate can be approved or rejected')
            identity.require_personal(db, version)
            if evaluation_id is None:
                db.execute('UPDATE skill_versions SET rejected=1 WHERE id=?', (version,))
                return
            evidence = json.loads(item['evidence'])
            if not isinstance(evidence, dict) or 'trial_manifest' not in evidence:
                raise StateConflict('Legacy candidate lacks grouped evidence; draft a new candidate')
            if item['parent'] != self.active(db, scope) or self.needs_review(db, version):
                raise StateConflict('Candidate baseline or memory dependencies are no longer current')
            if not evaluations.permits_release(db, evaluation_id, item['parent'], version,
                                               evidence['trial_manifest'], self.read(db, item['parent'])['markdown'],
                                               item['markdown']):
                raise StateConflict('A matching, complete and passing blind evaluation is required')
            db.execute('UPDATE skill_versions SET published_by_evaluation=? WHERE id=?', (evaluation_id, version))
            self.select(db, scope, version)
