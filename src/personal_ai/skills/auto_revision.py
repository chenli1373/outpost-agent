"""Durable project-level Skill feedback and publication state."""

from contextlib import nullcontext
from datetime import datetime, timezone
from difflib import unified_diff
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

from ..domain.calls import TRANSIENT_PROVIDER_ERRORS, NON_PATCHABLE_RUNTIME_REASONS, is_non_patchable_runtime_reason
from ..rsi.diagnosis import decision, require_revision
from ..domain.skill_repair import SKILL_REPAIR_MAX_ROUNDS, VALIDATION_RULES_CHANGED, SKILL_FAILURE_ROUTES, INCOMPATIBLE_VALIDATION_GROUP
from ..domain.usage import aggregate_token_usage
from ..persistence.database import StateConflict
from . import identity
from .loader import validate_dependency_snapshot


REVISION_MODEL_CHANGED = '请恢复提交时的服务模型，再从原检查点续跑'
SAMPLE_CHANGED = '样稿原始材料已变化，请重新提交验证材料'
PARENT_CHANGED = '项目当前生效 Skill 已变化'
AUTHORIZATION_CHANGED = '模型或自动发布授权已变化'
RESUME_CONDITION_REASONS = frozenset({
    'dispatch_budget_exhausted', 'daily_dispatch_budget_exhausted', 'service_interrupted',
})


class AutoRevisions:
    def __init__(self, store):
        self.store = store
        with store.session() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS skill_auto_revisions (
                    id INTEGER PRIMARY KEY, scope TEXT NOT NULL, project TEXT NOT NULL,
                    skill TEXT NOT NULL, parent TEXT NOT NULL, model TEXT NOT NULL,
                    feedback TEXT NOT NULL, ticket INTEGER, generation INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL, diagnostic TEXT, checkpoint TEXT NOT NULL DEFAULT '{}',
                    published_version TEXT, acknowledged INTEGER NOT NULL DEFAULT 0,
                    model_plan TEXT NOT NULL DEFAULT '{}',
                    runtime_origin TEXT NOT NULL DEFAULT '{}'
                );
                CREATE UNIQUE INDEX IF NOT EXISTS skill_auto_revision_pending
                    ON skill_auto_revisions(scope,project,skill)
                    WHERE status IN ('queued','running','waiting');
                UPDATE model_calls SET budget_owner=owner,budget_bucket='validation'
                    WHERE kind='skill_auto_revision' AND budget_owner IS NULL;
                BEGIN IMMEDIATE;
                UPDATE skill_auto_revisions SET status='waiting',diagnostic='service_interrupted'
                    WHERE status IN ('queued','running') AND EXISTS (
                        SELECT 1 FROM model_calls WHERE kind='skill_auto_revision'
                        AND owner=skill_auto_revisions.id AND stop_reason='pending'
                    );
                UPDATE skill_auto_revisions SET status='waiting',diagnostic='service_interrupted'
                    WHERE status='queued' AND diagnostic='service_stopped' AND (
                        SELECT stop_reason FROM model_calls WHERE kind='skill_auto_revision'
                        AND owner=skill_auto_revisions.id ORDER BY id DESC LIMIT 1
                    )='cancelled';
                UPDATE model_calls SET stop_reason='service_interrupted'
                    WHERE kind='skill_auto_revision' AND stop_reason='pending';
                UPDATE skill_auto_revisions SET status='queued' WHERE status='running';
                COMMIT;
            ''')
            if 'model_plan' not in {row['name'] for row in db.execute('PRAGMA table_info(skill_auto_revisions)')}:
                db.execute("ALTER TABLE skill_auto_revisions ADD COLUMN model_plan TEXT NOT NULL DEFAULT '{}'")
            if 'runtime_origin' not in {row['name'] for row in db.execute('PRAGMA table_info(skill_auto_revisions)')}:
                db.execute("ALTER TABLE skill_auto_revisions ADD COLUMN runtime_origin TEXT NOT NULL DEFAULT '{}'")

    @staticmethod
    def policy_key(scope, project, skill):
        return 'skill_auto_revision:' + json.dumps([scope, project, skill])

    @classmethod
    def policy(cls, db, scope, project, skill):
        row = db.execute('SELECT value FROM settings WHERE key=?', (cls.policy_key(scope, project, skill),)).fetchone()
        return json.loads(row[0]) if row else {'enabled': False, 'epoch': 0}

    def configure(self, scope, project, skill, enabled, *, models=None):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            policy = self.policy(db, scope, project, skill)
            changes = {}
            if enabled is not None and policy['enabled'] != enabled:
                changes['enabled'] = enabled
            if models is not None and policy.get('models', {}) != models:
                changes['models'] = models
            if changes:
                policy = policy | changes | {'epoch': policy['epoch'] + 1}
                db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)',
                           (self.policy_key(scope, project, skill), json.dumps(policy)))
                if not policy['enabled'] or 'models' in changes:
                    db.execute("""UPDATE skill_auto_revisions SET status='waiting',diagnostic='authorization_changed'
                        WHERE scope=? AND project=? AND skill=? AND status IN ('queued','running')""",
                               (scope, project, skill))
            return policy

    @staticmethod
    def read(db, number):
        row = db.execute('SELECT * FROM skill_auto_revisions WHERE id=?', (number,)).fetchone()
        if row is None:
            raise KeyError(number)
        return dict(row) | {'feedback': json.loads(row['feedback']), 'checkpoint': json.loads(row['checkpoint']),
                            'model_plan': json.loads(row['model_plan']),
                            'runtime_origin': json.loads(row['runtime_origin'])}

    def enqueue(self, skills, scope, project, model, feedback, ticket, *, model_plan=None, runtime_origin=None):
        require_revision(feedback)
        digest = sha256(project.encode()).hexdigest()
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            policy = self.policy(db, scope, project, skills.baseline)
            if not policy['enabled']:
                raise StateConflict('该项目尚未开启 Skill 自动发布')
            model_plan = model_plan or {}
            if model_plan.get('configured', {}) != policy.get('models', {}):
                raise StateConflict('项目模型配置已变化，请重新提交反馈')
            serialized_plan = json.dumps(model_plan)
            parent = skills._project_binding(db, scope, project) or skills.active(db, scope)
            skills.require_approved(db, scope, parent, digest)
            identity.require_personal(db, parent)
            submitted_digest = sha256(self.sample(db, scope, ticket).encode()).hexdigest() if ticket is not None else None
            row = db.execute("""SELECT id,feedback,ticket,model,parent,model_plan,status,published_version,checkpoint,generation,runtime_origin
                FROM skill_auto_revisions
                WHERE scope=? AND project=? AND skill=? ORDER BY id DESC LIMIT 1""",
                             (scope, project, skills.baseline)).fetchone()
            pending = row is not None and row['status'] in ('queued', 'running', 'waiting')
            if runtime_origin is None:
                runtime_origin = json.loads(row['runtime_origin']) if pending else {}
            if row:
                if pending and row['model'] != model:
                    raise StateConflict('待处理修订绑定了其他模型')
                previous = json.loads(row['feedback'])
                same_feedback = previous[-1].rstrip('\r\n') == feedback.rstrip('\r\n')
                previous_checkpoint = json.loads(row['checkpoint'])
                previous_digest = previous_checkpoint.get('sample_digest')
                same_ticket = ticket is None or ticket == row['ticket']
                same_sample = submitted_digest is None or submitted_digest == previous_digest
                duplicate_terminal_sample = (row['status'] in ('failed', 'no_change')
                                             and submitted_digest is not None and same_sample)
                if (row['model'] == model and same_feedback
                        and (same_ticket or duplicate_terminal_sample)
                        and model_plan == json.loads(row['model_plan'])
                        and (not pending or runtime_origin == json.loads(row['runtime_origin']))):
                    if row['status'] == 'published':
                        if parent == row['published_version'] and same_sample:
                            return self.read(db, row['id'])
                    elif parent == row['parent'] and (previous_digest is None or same_sample):
                        return self.read(db, row['id'])
            if pending and ticket is None:
                ticket = row['ticket']
                submitted_digest = previous_digest
            checkpoint = {'sample_digest': submitted_digest} if submitted_digest is not None else {}
            if pending:
                # 同一待处理修订追加反馈或替换材料，不清零修复历史和预算。
                for key in ('repairs', 'history', 'previous_planned_calls', 'validation_history', 'validation_limit_override', 'decision_history'):
                    if key in previous_checkpoint:
                        checkpoint[key] = previous_checkpoint[key]
                if previous_checkpoint.get('repairs', 0) >= SKILL_REPAIR_MAX_ROUNDS:
                    raise StateConflict('本次修订的修复轮次已耗尽，不能通过追加反馈或替换验证输入重新开始')
                checkpoint['decision_history'] = [*checkpoint.get('decision_history', []), {
                    'reason': 'feedback_updated' if not same_feedback else 'validation_inputs_updated',
                    'generation': row['generation'], 'feedback': previous,
                    'runtime_origin': json.loads(row['runtime_origin']),
                    'checkpoint': {key: value for key, value in previous_checkpoint.items()
                                   if key not in ('history', 'validation_history', 'decision_history', 'completed_call')},
                }]
                updated = previous if same_feedback else [*previous, feedback]
                db.execute('''UPDATE skill_auto_revisions SET parent=?,feedback=?,ticket=?,generation=generation+1,
                    status=?,checkpoint=?,diagnostic=?,model_plan=?,runtime_origin=? WHERE id=?''',
                           (parent, json.dumps(updated, ensure_ascii=False), ticket, 'queued' if ticket else 'waiting',
                            json.dumps(checkpoint),
                            None if ticket else 'sample_required', serialized_plan, json.dumps(runtime_origin, ensure_ascii=False), row['id']))
                number = row['id']
            else:
                number = db.execute('''INSERT INTO skill_auto_revisions
                    (scope,project,skill,parent,model,feedback,ticket,status,checkpoint,diagnostic,model_plan,runtime_origin)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
                                    (scope, project, skills.baseline, parent, model,
                                     json.dumps([feedback], ensure_ascii=False), ticket,
                                     'queued' if ticket else 'waiting',
                                     json.dumps(checkpoint),
                                     None if ticket else 'sample_required', serialized_plan, json.dumps(runtime_origin, ensure_ascii=False))).lastrowid
            return self.read(db, number)

    @staticmethod
    def sample(db, scope, ticket):
        row = db.execute('SELECT source,input,status FROM tickets WHERE id=?', (ticket,)).fetchone()
        if row is None or not Path(row['source']).is_relative_to(scope):
            raise KeyError(ticket)
        if row['status'] != 'accepted':
            raise StateConflict('请选择已接受的周报工单作为真实样稿材料')
        return row['input']

    def claim(self, scope, model):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            auth = db.execute('SELECT epoch FROM inbox_policies WHERE source=? AND model=? AND NOT paused',
                              (scope, model)).fetchone()
            if auth is None:
                return None
            usage = self.store.daily_budget(db)
            budget_available = usage['limit'] is not None and usage['used'] < usage['limit']
            rows = db.execute("""SELECT id,checkpoint FROM skill_auto_revisions
                WHERE scope=? AND model=? AND status='queued' ORDER BY id""", (scope, model))
            for row in rows:
                if not budget_available:
                    checkpoint = json.loads(row['checkpoint'])
                    if not self._can_check_without_budget(checkpoint):
                        continue
                job = self.read(db, row['id'])
                policy = self.policy(db, scope, job['project'], job['skill'])
                db.execute("UPDATE skill_auto_revisions SET status='running' WHERE id=?", (job['id'],))
                return job | {'scope_epoch': auth['epoch'], 'policy_epoch': policy['epoch']}
            return None

    @staticmethod
    def _can_check_without_budget(checkpoint):
        if 'completed_call' in checkpoint or 'coverage_review' in checkpoint:
            return True
        cases = checkpoint.get('validation_cases')
        if 'candidate' not in checkpoint or not cases:
            return False
        verified = set(checkpoint.get('verified', ()))
        if any('delivery' not in case for case in cases):
            return False
        samples = checkpoint.get('samples', {})
        for case in cases:
            name = case['name']
            if name not in samples:
                return False
            if name not in verified:
                # A saved sample can be checked locally before independent review.
                return True
        return True

    def verify(self, db, skills, job):
        identity.require_personal(db, job['parent'])
        current = self.read(db, job['id'])
        if current['generation'] != job['generation'] or current['status'] != 'running':
            raise StateConflict('反馈或修订状态已变化')
        scope, project = job['scope'], job['project']
        policy = self.policy(db, scope, project, job['skill'])
        auth = db.execute('SELECT epoch FROM inbox_policies WHERE source=? AND model=? AND NOT paused',
                          (scope, job['model'])).fetchone()
        if not policy['enabled'] or policy['epoch'] != job['policy_epoch'] or auth is None or auth[0] != job['scope_epoch']:
            raise StateConflict(AUTHORIZATION_CHANGED)
        return self._verify_inputs(db, skills, current)

    def _verify_inputs(self, db, skills, job):
        scope, project = job['scope'], job['project']
        if job['parent'] != (skills._project_binding(db, scope, project) or skills.active(db, scope)):
            raise StateConflict(PARENT_CHANGED)
        skills.require_approved(db, scope, job['parent'], sha256(project.encode()).hexdigest())
        sample = self.sample(db, scope, job['ticket'])
        sample_digest = job['checkpoint'].get('sample_digest')
        if sample_digest is not None and sample_digest != sha256(sample.encode()).hexdigest():
            raise StateConflict(SAMPLE_CHANGED)
        return sample

    def save(self, job, checkpoint, *, status='running', diagnostic=None, db=None):
        with (self.store.session() if db is None else nullcontext(db)) as db:
            db.execute("""UPDATE skill_auto_revisions SET checkpoint=?,status=?,diagnostic=?
                WHERE id=? AND generation=? AND status='running'""",
                       (json.dumps(checkpoint, ensure_ascii=False), status, diagnostic, job['id'], job['generation']))

    def publish(self, skills, job, checkpoint, packet):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            if self.verify(db, skills, job) != packet:
                raise StateConflict('验证材料已变化')
            if (not checkpoint.get('validation_plan') or
                    checkpoint.get('reviewed_candidate_digest') != sha256(checkpoint['candidate'].encode()).hexdigest()):
                raise StateConflict('发布前须冻结验收计划并完成当前候选审查')
            cases = {case['name'] for case in checkpoint.get('validation_cases', ())}
            samples = checkpoint.get('samples', {})
            reviews = checkpoint.get('sample_reviews', {})
            if (not cases or cases != set(checkpoint.get('verified', ()))
                    or any(not samples.get(name, '').strip() or reviews.get(name, {}).get('verdict') != 'pass'
                           for name in cases)):
                raise StateConflict('发布前须通过全部样稿条件验证')
            parent = skills.read(db, job['parent'])
            validate_dependency_snapshot(json.loads(parent['dependencies']), skills.capability_registry)
            digest = sha256(job['project'].encode()).hexdigest()
            version = skills.baseline.removesuffix('v1') + uuid4().hex
            db.execute('''INSERT INTO skill_versions(id,markdown,scope,project_digest,parent,metadata,dependencies,evidence)
                VALUES (?,?,?,?,?,?,?,?)''', (version, checkpoint['candidate'], job['scope'], digest, job['parent'],
                                              parent['metadata'], parent['dependencies'],
                                              json.dumps({'feedback': [], 'auto_revision': job['id']})))
            db.execute('''INSERT INTO skill_memory_dependencies(version,memory)
                SELECT ?,memory FROM skill_memory_dependencies WHERE version=?''', (version, job['parent']))
            identity.inherit_personal(db, version, job['parent'])
            db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)',
                       (skills._project_setting(job['scope'], digest), version))
            db.execute("UPDATE skill_auto_revisions SET status='published',published_version=?,checkpoint=? WHERE id=?",
                       (version, json.dumps(checkpoint, ensure_ascii=False), job['id']))
            return version

    @staticmethod
    def validation_limit(checkpoint):
        # Planning, candidate generation and consistency review share the original dispatch allowance.
        return checkpoint.get('validation_limit_override',
                              checkpoint.get('previous_planned_calls', 0) + 3 + 2 * len(checkpoint.get('validation_cases', ())))

    @staticmethod
    def _legacy_plan_group_error(job):
        checkpoint = job['checkpoint']
        return (job['status'] == 'waiting' and job['diagnostic'] == INCOMPATIBLE_VALIDATION_GROUP
                and checkpoint.get('stage') == 'Skill validation plan'
                and checkpoint.get('clarification_required')
                and 'validation_plan' not in checkpoint and 'candidate' not in checkpoint)

    def model_retry_budget(self, db, job):
        diagnostic = job['diagnostic'] or ''
        if job['status'] == 'waiting' and (
                self._legacy_plan_group_error(job) or diagnostic in TRANSIENT_PROVIDER_ERRORS
                or diagnostic in ('ContextLimit', VALIDATION_RULES_CHANGED, 'output_limit', 'timeout', 'provider_authentication',
                                  'provider_quota_exhausted', 'service_interrupted',
                                  'authorization_required_after_restore',
                                  'dispatch_budget_exhausted', 'daily_dispatch_budget_exhausted')
                or diagnostic.startswith(('Skill 验收计划格式无效（', 'Skill 一致性审查结果格式无效（', '样稿审查结果格式无效（', 'Skill 覆盖核查结果格式无效（'))):
            return self.store.dispatch_budget(db, 'skill_auto_revision', job['id'], 'validation',
                                              self.validation_limit(job['checkpoint']))
        return None

    def can_check_after_restore(self, job):
        return (job['diagnostic'] == 'authorization_required_after_restore'
                and self._can_check_without_budget(job['checkpoint']))

    @staticmethod
    def missing_sample_evidence(job):
        if job['status'] != 'waiting':
            return False
        checkpoint = job['checkpoint']
        review = checkpoint.get('sample_reviews', {}).get(checkpoint.get('sample_review_case'), {})
        return review.get('verdict') == 'missing_evidence'

    def resume(self, skills, scope, number, *, extra_calls=0, validate_model=None, service_model=None, recheck=False):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            job = self.read(db, number)
            if job['scope'] != scope:
                raise KeyError(number)
            if service_model is not None and job['model'] != service_model:
                raise StateConflict(REVISION_MODEL_CHANGED)
            if recheck:
                if (extra_calls or job['status'] != 'no_change' or job['diagnostic'] != 'covered_by_baseline'
                        or job['checkpoint'].get('coverage_review') is not None
                        or job['checkpoint'].get('repairs', 0) >= SKILL_REPAIR_MAX_ROUNDS):
                    raise StateConflict('仅可补核查尚无独立覆盖证据且修复轮次未耗尽的无需修改结论')
                if db.execute("""SELECT 1 FROM skill_auto_revisions WHERE scope=? AND project=? AND skill=?
                    AND status IN ('queued','running','waiting') AND id<>?""",
                              (scope, job['project'], job['skill'], number)).fetchone():
                    raise StateConflict('项目已有待处理修订，请先处理该修订')
                budget = self.store.dispatch_budget(db, 'skill_auto_revision', number, 'validation',
                                                    self.validation_limit(job['checkpoint']))
                daily = self.store.daily_budget(db)
                if budget['used'] >= budget['limit'] or daily['limit'] is None or daily['used'] >= daily['limit']:
                    raise StateConflict('原修订或当日额度不足，不能启动补核查')
            if job['diagnostic'] == PARENT_CHANGED:
                raise StateConflict(PARENT_CHANGED)
            legacy_plan_error = self._legacy_plan_group_error(job)
            if job['checkpoint'].get('clarification_required') and not legacy_plan_error:
                raise StateConflict('请先提交澄清后的长期反馈，再重新验证')
            if self.missing_sample_evidence(job):
                raise StateConflict(f'{job["diagnostic"]} 请补齐证据并重新提交验收材料。')
            policy = self.policy(db, scope, job['project'], job['skill'])
            if (job['status'] != 'waiting' and not recheck) or job['ticket'] is None or not policy['enabled']:
                raise StateConflict('续跑需要等待中的候选、样稿材料及当前发布授权')
            if db.execute('SELECT epoch FROM inbox_policies WHERE source=? AND model=? AND NOT paused',
                          (scope, job['model'])).fetchone() is None:
                raise StateConflict('请先恢复周报收件箱模型授权')
            if policy.get('models', {}) != job['model_plan'].get('configured', {}):
                raise StateConflict('项目角色模型已变化，请重新提交反馈以重新冻结模型')
            diagnostic = job['diagnostic']
            retry_budget = self.model_retry_budget(db, job)
            retry_budget_exhausted = retry_budget is not None and retry_budget['used'] >= retry_budget['limit']
            check_only = not extra_calls and self.can_check_after_restore(job)
            if not (extra_calls or check_only) and (diagnostic == 'dispatch_budget_exhausted' or retry_budget_exhausted):
                raise StateConflict('请先为本次候选修订追加模型派发额度')
            budget_wait = diagnostic in ('dispatch_budget_exhausted', 'daily_dispatch_budget_exhausted')
            if extra_calls and not (budget_wait or retry_budget_exhausted):
                raise StateConflict('仅可为因预算等待的候选修订追加额度')
            if not check_only and (budget_wait or retry_budget is not None):
                daily = self.store.daily_budget(db)
                if daily['limit'] is None or daily['used'] >= daily['limit']:
                    raise StateConflict('当日共享模型额度已用完')
            self._verify_inputs(db, skills, job)
            if validate_model is not None:
                for selection in job['model_plan'].get('roles', {}).values():
                    validate_model(selection)
            if legacy_plan_error:
                checkpoint = dict(job['checkpoint'])
                checkpoint['decision_history'] = [*checkpoint.get('decision_history', []), {
                    'reason': 'plan_protocol_reclassification', 'status': job['status'],
                    'diagnostic': job['diagnostic'], 'generation': job['generation'],
                    'failure_kind': checkpoint.get('failure_kind'),
                }]
                checkpoint.pop('clarification_required', None)
                checkpoint.update(failure_kind='protocol', plan_error=INCOMPATIBLE_VALIDATION_GROUP)
                db.execute('UPDATE skill_auto_revisions SET checkpoint=? WHERE id=?',
                           (json.dumps(checkpoint, ensure_ascii=False), number))
            if recheck:
                checkpoint = dict(job['checkpoint'])
                history = list(checkpoint.get('decision_history', ()))
                history.append({'status': job['status'], 'diagnostic': job['diagnostic'],
                                'generation': job['generation'],
                                'checkpoint': {key: value for key, value in checkpoint.items() if key != 'decision_history'}})
                checkpoint.update(decision_history=history, coverage_recheck=True, revalidate_rules=True)
                db.execute('UPDATE skill_auto_revisions SET checkpoint=?,acknowledged=0 WHERE id=?',
                           (json.dumps(checkpoint, ensure_ascii=False), number))
            if diagnostic == VALIDATION_RULES_CHANGED:
                checkpoint = job['checkpoint'] | {'revalidate_rules': True}
                db.execute('UPDATE skill_auto_revisions SET checkpoint=? WHERE id=?',
                           (json.dumps(checkpoint, ensure_ascii=False), number))
            review_failures = {
                'Weekly validation review': '样稿审查结果格式无效（',
                'Skill consistency review': 'Skill 一致性审查结果格式无效（',
            }
            checkpoint = job['checkpoint']
            stage = checkpoint.get('stage')
            prefix = review_failures.get(stage)
            if prefix and diagnostic and diagnostic.startswith(prefix) and diagnostic.endswith('）'):
                latest = diagnostic[len(prefix):-1]
                # Move the stopping diagnosis into the same retry slot used by a budget pause.
                if stage == 'Weekly validation review':
                    errors = dict(checkpoint.get('sample_review_errors', {}))
                    case = checkpoint.get('sample_review_case')
                    previous = errors.get(case)
                    replacement = {'sample_review_errors': errors | {case: latest}} if case else {}
                else:
                    previous = checkpoint.get('consistency_review_error')
                    replacement = {'consistency_review_error': latest}
                if replacement and previous != latest:
                    history = [*checkpoint.get('decision_history', ()), {
                        'reason': 'review_protocol_resume', 'generation': job['generation'], 'stage': stage,
                        'diagnostic': diagnostic, 'previous_format_error': previous,
                        **({'case': case} if stage == 'Weekly validation review' else {}),
                    }]
                    checkpoint = checkpoint | replacement | {'decision_history': history}
                    db.execute('UPDATE skill_auto_revisions SET checkpoint=? WHERE id=?',
                               (json.dumps(checkpoint, ensure_ascii=False), number))
            self.store.add_dispatch_budget(db, 'skill_auto_revision', number, extra_calls)
            db.execute("""UPDATE skill_auto_revisions SET status='queued',diagnostic=NULL,generation=generation+1
                WHERE id=?""", (number,))
            return self.read(db, number)

    def recent(self, scope, project, skill):
        with self.store.session() as db:
            db.execute('BEGIN')
            rows = db.execute("""SELECT id,status,generation,ticket,published_version,
                json_extract(checkpoint,'$.stage') AS stage
                FROM skill_auto_revisions WHERE scope=? AND project=? AND skill=?
                ORDER BY id DESC LIMIT 20""", (scope, project, skill)).fetchall()
            return [dict(row) | {'usage': self.store.usage(db, 'skill_auto_revision', row['id'], reveal=False)}
                    for row in rows]

    @staticmethod
    def progress(checkpoint):
        cases = checkpoint.get('validation_cases', ())
        verified = set(checkpoint.get('verified', ()))
        return {
            'repair_rounds': {'used': checkpoint.get('repairs', 0), 'limit': SKILL_REPAIR_MAX_ROUNDS},
            'validation_progress': {'verified': sum(case['name'] in verified for case in cases),
                                    'total': len(cases)},
        }

    def status(self, skills, scope, number, *, include_artifacts=False):
        with self.store.session() as db:
            db.execute('BEGIN')
            row = db.execute("""SELECT id,project,status,generation,ticket,parent,published_version,acknowledged,
                diagnostic,checkpoint,feedback,runtime_origin,json_extract(checkpoint,'$.stage') AS stage,
                COALESCE((SELECT calls FROM dispatch_budget_additions
                    WHERE kind='skill_auto_revision' AND owner=skill_auto_revisions.id),0) AS extra_calls
                FROM skill_auto_revisions WHERE id=? AND scope=? AND skill=?""",
                             (number, scope, skills.baseline)).fetchone()
            if row is None:
                raise KeyError(number)
            version = skills._project_binding(db, scope, row['project']) or skills.active(db, scope)
            detail = dict(row)
            checkpoint = json.loads(detail.pop('checkpoint'))
            feedback = json.loads(detail.pop('feedback'))
            origin = json.loads(detail.pop('runtime_origin'))
            detail['runtime_origin'] = {key: value for key, value in origin.items() if key != 'content'}
            progress = self.progress(checkpoint)
            if 'failure_kind' in checkpoint:
                detail['failure_kind'] = checkpoint['failure_kind']
            if 'context_limit' in checkpoint:
                detail['context_limit'] = checkpoint['context_limit']
            if include_artifacts:
                candidate = checkpoint.get('candidate')
                baseline = skills.read(db, row['parent'])['markdown'] if (candidate is not None
                    or checkpoint.get('no_change_proposed')) else None
                detail['artifacts'] = {
                    'feedback': feedback, 'candidate': candidate, 'runtime_origin': origin,
                    'coverage_baseline': baseline if checkpoint.get('no_change_proposed') else None,
                    'candidate_diff': '\n'.join(unified_diff(baseline.splitlines(), candidate.splitlines(),
                                                           fromfile='基线', tofile='候选', lineterm='')) + '\n'
                    if candidate is not None else None,
                    **{key: checkpoint.get(key) for key in (
                        'validation_plan', 'plan_error', 'reviewed_candidate_digest', 'consistency_review',
                        'validation_cases', 'samples', 'sample_reviews', 'sample_review_errors', 'sample_review_requests',
                        'verified', 'history', 'rejected_candidate_diff', 'consistency_review_error',
                        'validation_contract', 'validation_history', 'coverage_review', 'coverage_review_error',
                        'no_change_proposed')},
                    'decision_history': [
                        entry | {'checkpoint': {key: value for key, value in entry['checkpoint'].items()
                                                if key != 'completed_call'}}
                        if 'checkpoint' in entry else entry
                        for entry in checkpoint.get('decision_history', ())
                    ],
                }
            return detail | progress | {
                'active_version': version,
                'usage': self.store.usage(db, 'skill_auto_revision', number, reveal=False),
            }

    def diagnose(self, skills, scope, number, *, service_model=None):
        """只读分类；没有 Runtime 故障身份时不声称 Harness 自修可用。"""
        with self.store.session() as db:
            db.execute('BEGIN')
            job = self.read(db, number)
            if job['scope'] != scope or job['skill'] != skills.baseline:
                raise KeyError(number)
            checkpoint = job['checkpoint']
            reason = job['diagnostic'] or ''
            repairs = self.progress(checkpoint)['repair_rounds']
            validation_budget = self.store.dispatch_budget(db, 'skill_auto_revision', number, 'validation',
                                                           self.validation_limit(checkpoint))
            daily_budget = self.store.daily_budget(db)
            external_reasons = {'ContextLimit', 'timeout', 'dispatch_budget_exhausted',
                                'daily_dispatch_budget_exhausted', 'service_interrupted',
                                'authorization_required_after_restore', 'authorization_changed', AUTHORIZATION_CHANGED,
                                REVISION_MODEL_CHANGED, VALIDATION_RULES_CHANGED}
            policy = self.policy(db, scope, job['project'], job['skill'])
            inbox = db.execute('SELECT paused FROM inbox_policies WHERE source=? AND model=?',
                               (scope, job['model'])).fetchone()
            source_enabled = inbox is not None and not inbox['paused']
            suggested_layer = None
            version_details = {}
            if job['status'] in ('queued', 'running'):
                category, action = 'in_progress', '查询原修订进度，不重复提交或派发。'
            elif job['status'] == 'published':
                active_version = skills._project_binding(db, scope, job['project']) or skills.active(db, scope)
                published_version = job['published_version']
                version_details = {'published_version': published_version, 'active_version': active_version}
                last_rollback = next((entry for entry in reversed(checkpoint.get('decision_history', ()))
                                      if entry.get('reason') == 'publication_rollback'), None)
                if last_rollback is not None:
                    version_details['last_rollback'] = last_rollback
                category = 'finished'
                if published_version == active_version:
                    action = '当前生效版本由本次修订发布。可核对已保存的候选、样稿和审查记录。'
                else:
                    action = '可核对历史发布版本的候选、样稿和审查记录，以及项目当前生效版本。'
            elif job['status'] == 'no_change':
                category, action = 'finished', '本次结论为无需修改。可核对已保存的覆盖审查和诊断。'
            elif job['status'] == 'waiting' and reason in RESUME_CONDITION_REASONS:
                category = 'external_condition'
                command = f'--source weekly resume-skill-revision {number}'
                daily_blocked = daily_budget['limit'] is None or daily_budget['used'] >= daily_budget['limit']
                action = '恢复每日额度后，确认继续时用' if daily_blocked else '确认继续时用'
                if reason == 'dispatch_budget_exhausted' or validation_budget['used'] >= validation_budget['limit']:
                    command += ' --extra-calls 次数'
                action += f' {command} 从原检查点续跑。'
                if not source_enabled:
                    action = f'请先恢复周报收件箱模型授权。{action}'
                if not policy['enabled']:
                    action = f'请先恢复项目的修订发布授权。{action}'
                if reason == 'service_interrupted':
                    action = f'上次调用结果未保存。{action}'
            elif reason in external_reasons or is_non_patchable_runtime_reason(reason):
                category, action = 'external_condition', '先解决容量、供应商、授权或预算条件，再按原检查点恢复；不靠修改Skill绕过。'
            elif (checkpoint.get('clarification_required') or reason in ('sample_required', SAMPLE_CHANGED, PARENT_CHANGED)
                  or self.missing_sample_evidence(job)):
                category, action = 'input_required', '补齐明确反馈或获准材料，不让Agent编造缺失信息。'
            elif repairs['used'] >= repairs['limit']:
                category, action = 'manual_review', '自修轮次已耗尽，保留失败与候选证据，不清零或换编号重跑。'
            elif checkpoint.get('failure_kind') in SKILL_FAILURE_ROUTES:
                category, suggested_layer, action = SKILL_FAILURE_ROUTES[checkpoint['failure_kind']]
                if category == 'protocol_failure' and self.model_retry_budget(db, job) is not None:
                    command = f'--source weekly resume-skill-revision {number}'
                    if validation_budget['used'] >= validation_budget['limit']:
                        action += ' 本修订的验证派发额度已用完。'
                        command += ' --extra-calls 次数'
                    if daily_budget['limit'] is None or daily_budget['used'] >= daily_budget['limit']:
                        action += ' 请先恢复当日共享模型额度。'
                    if not source_enabled:
                        action += ' 请先恢复周报收件箱模型授权。'
                    if not policy['enabled']:
                        action += ' 请先恢复项目的修订发布授权。'
                    action += f' 确认继续时用 {command} 从原检查点续跑。'
            else:
                category, action = 'unclassified', '证据不足以确定修复层级，先检查原失败阶段与已有记录。'
            return {
                'revision_id': number, 'generation': job['generation'], 'status': job['status'],
                'improvement': decision(f'revision:{number}', category, suggested_layer,
                                        exhausted=repairs['used'] >= repairs['limit']),
                'stage': checkpoint.get('stage'),
                'reason': reason if reason in external_reasons | NON_PATCHABLE_RUNTIME_REASONS else category,
                'category': category,
                'suggested_layer': suggested_layer,
                'next_action': action, 'repair_rounds': repairs,
                'automatic_repairs_exhausted': repairs['used'] >= repairs['limit'],
                'harness_entry_available': False,
                'harness_gap': '现有第二层交接绑定Runtime任务及执行轮次；Skill修订尚无对应交接入口。',
                'authorization': {'source_enabled': source_enabled,
                                  'project_enabled': policy['enabled'],
                                  'service_model_matches': service_model is None or job['model'] == service_model,
                                  'role_models_match': policy.get('models', {}) == job['model_plan'].get('configured', {})},
                'validation_budget': validation_budget,
                'daily_budget': daily_budget,
                'usage': self.store.usage(db, 'skill_auto_revision', number, reveal=False),
                'context_limit': checkpoint.get('context_limit'),
                **version_details,
            }

    def attention(self, skills, scope, *, service_model=None, budget_blocked_model=None):
        with self.store.session() as db:
            db.execute('BEGIN')
            items = []
            for row in db.execute("""SELECT id FROM skill_auto_revisions
                    WHERE scope=? AND (status IN ('waiting','failed','published','no_change')
                        OR (status='queued' AND (model<>? OR model=?)))
                    AND NOT acknowledged ORDER BY id""", (scope, service_model, budget_blocked_model)):
                job = self.read(db, row[0])
                if job['status'] == 'published':
                    try:
                        self._require_rollback(db, skills, scope, job)
                    except StateConflict as error:
                        job['rollback_blocker'] = str(error)
                if job['status'] == 'queued':
                    if service_model is not None and job['model'] != service_model:
                        job['diagnostic'] = 'service_model_changed'
                    elif self._can_check_without_budget(job['checkpoint']):
                        continue
                    else:
                        job['diagnostic'] = 'daily_dispatch_budget_exhausted'
                output_limited = job['status'] == 'waiting' and job['diagnostic'] == 'output_limit'
                job['usage'] = self.store.usage(db, 'skill_auto_revision', row[0], reveal=output_limited)
                if output_limited:
                    calls = job['usage'].pop('calls')
                    if calls and calls[-1]['stop_reason'] == 'output_limit':
                        raw_usage = calls[-1]['token_usage']
                        breakdown = aggregate_token_usage([json.loads(raw_usage) if raw_usage else None])
                        job['last_call_output'] = breakdown['output']
                        job['last_call_reasoning'] = breakdown['reasoning']
                if (budget := self.model_retry_budget(db, job)) is not None:
                    job['model_retry_budget'] = budget
                items.append(job)
            return items

    def acknowledge(self, scope, number):
        with self.store.session() as db:
            changed = db.execute("UPDATE skill_auto_revisions SET acknowledged=1 WHERE scope=? AND id=? AND status IN ('published','no_change')",
                                 (scope, number))
            if changed.rowcount != 1:
                raise KeyError(number)

    @staticmethod
    def _require_rollback(db, skills, scope, job):
        if job['scope'] != scope:
            raise KeyError(job['id'])
        if job['status'] != 'published' or skills._project_binding(db, scope, job['project']) != job['published_version']:
            raise StateConflict('仅可回滚当前生效的自动修订版本')
        digest = sha256(job['project'].encode()).hexdigest()
        skills.require_approved(db, scope, job['parent'], digest)
        return digest

    def rollback(self, skills, scope, number):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            job = self.read(db, number)
            digest = self._require_rollback(db, skills, scope, job)
            db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)',
                       (skills._project_setting(scope, digest), job['parent']))
            checkpoint = job['checkpoint']
            checkpoint.setdefault('decision_history', []).append({
                'reason': 'publication_rollback', 'from_version': job['published_version'],
                'to_version': job['parent'], 'at': datetime.now(timezone.utc).isoformat(),
            })
            db.execute('UPDATE skill_auto_revisions SET acknowledged=1,checkpoint=? WHERE id=?',
                       (json.dumps(checkpoint, ensure_ascii=False), number))
            db.execute("""UPDATE skill_auto_revisions SET status='waiting',diagnostic=?
                WHERE scope=? AND project=? AND skill=? AND parent=? AND status IN ('queued','running','waiting')""",
                       (PARENT_CHANGED, scope, job['project'], job['skill'], job['published_version']))
            return job['parent']
