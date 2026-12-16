"""个人包候选的冻结依据与原子保存；不授予模型调用或发布权限。"""

from pathlib import Path, PurePosixPath
from hashlib import sha256
from difflib import unified_diff
from datetime import datetime
import json
from uuid import uuid4

from pydantic import ValidationError

from ..artifacts.file_evidence import capture_verified_file
from ..evaluation.read_replay import read_replay_manifest
from ..evaluation.runner import PackageReplayCase, RuntimeCase
from ..agents.executor import (INLINE_SKILL_INSTRUCTIONS, SKILL_INVOCATION_SEPARATOR, render_runtime_skill,
                               runtime_skill_prompt, runtime_skill_resources_prompt, runtime_skill_reference_prompt)
from ..domain.preference import one_off_feedback
from ..domain.session import Message
from ..agents.experience import SkillValidationPlan, SkillPatchError
from ..agents.reviewer import fenced_json
from ..rsi.interruption import interruption_notice
from ..rsi.practices import PRACTICE_NOTICE, invalid_practices, record_source
from ..rsi.reflection import saved_reflection
from ..rsi.versions import version_state
from ..domain.skill_repair import PACKAGE_COMPARISON_MAX_CASES, REPEATED_CANDIDATE, REPEATED_REGRESSION, SKILL_REPAIR_MAX_ROUNDS
from ..agents.skill_package import apply_package_patch, editable_documents
from ..persistence.database import StateConflict, comparable_packet, holdout_material_key
from ..runtime.skill_invocation import REPLAY_INVOCATION_FILE
from .identity import require_personal, inherit_personal
from .library import SkillLibrary, _first_skill_line
from .package import MAX_FILE_BYTES, PackageFile, SkillPackage


def frozen_skill_invocation(context):
    return next((message if message['kind'] == 'skill_invocation' else message['invocation']
                 for message in context
                 if message['kind'] == 'skill_invocation' or message.get('navigation') == 'invocation-v1'), None)


def package_holdout_conflicts(inputs, holdouts, regressions, original_files, *, prior_materials=()):
    conditions = inputs.get('replay_conditions') or {}
    context = conditions.get('context', ())
    invocation = frozen_skill_invocation(context)
    historical = [inputs['feedback'], *inputs.get('feedback_history', ()), *original_files.values()]
    if content := inputs.get('origin', {}).get('content'):
        historical.append(content)
    if conditions:
        historical.append(conditions['goal'])
    historical.extend(message['content'] for message in context if 'content' in message)
    if invocation and invocation['arguments'].strip():
        historical.append(invocation['arguments'])
    names = {'原任务对照'}
    for case in regressions:
        names.add(case.name.strip())
        historical.extend([case.packet, *case.material_turns(), *case.read_files.values()])
    frozen = {holdout_material_key(text) for text in historical}
    frozen.update(holdout_material_key(text) for text in prior_materials if text.strip())
    conflicts = []
    for case in holdouts:
        texts = [case.packet, *case.material_turns(), *case.read_files.values()]
        if case.name.strip() in names:
            conflicts.append('真实留出与原任务、反馈或回归案例重复。案例名称重复，请换一个名称')
        elif any(holdout_material_key(text) in frozen for text in texts):
            conflicts.append('真实留出与原任务、反馈或回归案例重复，请换一份未参与改进的材料')
        else:
            conflicts.append(None)
        names.add(case.name.strip())
    return conflicts


def check_package_holdout_overlap(inputs, holdouts, regressions, original_files):
    for reason in package_holdout_conflicts(inputs, holdouts, regressions, original_files):
        if reason:
            raise StateConflict(reason)


class PackageCandidates:
    def __init__(self, library: SkillLibrary, *, preferences_authorized=None):
        self.preferences_authorized = preferences_authorized
        self.library = library
        self.store = library.store
        with self.store.session() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS skill_package_candidates (
                    id INTEGER PRIMARY KEY,
                    request_digest TEXT NOT NULL UNIQUE,
                    parent TEXT NOT NULL REFERENCES skill_installations(version),
                    inputs TEXT NOT NULL,
                    candidate_digest TEXT, candidate_attempt INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS skill_practice_receipts (
                    evidence TEXT PRIMARY KEY,
                    candidate INTEGER NOT NULL REFERENCES skill_package_candidates(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS skill_practice_sources (
                    evidence TEXT PRIMARY KEY REFERENCES skill_practice_receipts(evidence) ON DELETE CASCADE,
                    owner INTEGER NOT NULL, work INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS practice_receipts_by_candidate ON skill_practice_receipts(candidate);
                CREATE TABLE IF NOT EXISTS rsi_weekly_cache (
                    project TEXT PRIMARY KEY, since TEXT NOT NULL, latest INTEGER NOT NULL,
                    total INTEGER NOT NULL, summary TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rsi_feedback_events (
                    candidate INTEGER PRIMARY KEY REFERENCES skill_package_candidates(id) ON DELETE CASCADE,
                    project TEXT NOT NULL, version TEXT NOT NULL, rules TEXT NOT NULL, signature TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS rsi_feedback_project ON rsi_feedback_events(project,created_at);
                CREATE TABLE IF NOT EXISTS skill_package_holdouts (
                    candidate INTEGER PRIMARY KEY REFERENCES skill_package_candidates(id),
                    manifest TEXT NOT NULL, digest TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS skill_package_recoveries (
                    original INTEGER PRIMARY KEY REFERENCES skill_package_candidates(id),
                    recovered INTEGER NOT NULL UNIQUE REFERENCES skill_package_candidates(id),
                    request TEXT NOT NULL, evidence TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS skill_package_budget_changes (
                    id INTEGER PRIMARY KEY,
                    candidate INTEGER NOT NULL REFERENCES skill_package_candidates(id),
                    expected_total INTEGER NOT NULL,
                    total_limit INTEGER NOT NULL,
                    added_calls INTEGER NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(candidate,expected_total,total_limit)
                );
                CREATE TABLE IF NOT EXISTS skill_package_revision_lineage (
                    candidate INTEGER PRIMARY KEY REFERENCES skill_package_candidates(id),
                    root INTEGER NOT NULL REFERENCES skill_package_candidates(id),
                    previous INTEGER REFERENCES skill_package_candidates(id),
                    superseded_by INTEGER REFERENCES skill_package_candidates(id)
                );
                CREATE TABLE IF NOT EXISTS skill_package_replay_materials (
                    candidate INTEGER PRIMARY KEY REFERENCES skill_package_candidates(id),
                    request TEXT NOT NULL, files TEXT NOT NULL, digest TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS skill_package_replay_cases (
                    candidate INTEGER PRIMARY KEY REFERENCES skill_package_candidates(id),
                    cases TEXT NOT NULL, digest TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS skill_package_scenario_bindings (
                    candidate INTEGER PRIMARY KEY REFERENCES skill_package_candidates(id),
                    bindings TEXT NOT NULL, digest TEXT NOT NULL, plan_digest TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS skill_package_trial_versions (
                    candidate INTEGER NOT NULL REFERENCES skill_package_candidates(id),
                    digest TEXT NOT NULL, version TEXT NOT NULL UNIQUE REFERENCES skill_installations(version),
                    PRIMARY KEY(candidate,digest)
                );
                CREATE TABLE IF NOT EXISTS skill_package_candidate_history (
                    candidate INTEGER NOT NULL REFERENCES skill_package_candidates(id),
                    attempt INTEGER NOT NULL, digest TEXT NOT NULL, review TEXT NOT NULL,
                    review_model TEXT NOT NULL, rules_digest TEXT NOT NULL, plan_digest TEXT NOT NULL,
                    diff TEXT NOT NULL, PRIMARY KEY(candidate,attempt)
                );
                CREATE TABLE IF NOT EXISTS skill_package_alternatives (
                    candidate INTEGER NOT NULL REFERENCES skill_package_candidates(id),
                    attempt INTEGER NOT NULL, evaluation INTEGER NOT NULL UNIQUE,
                    objective TEXT NOT NULL, metrics TEXT NOT NULL, payload_digest TEXT NOT NULL,
                    request TEXT NOT NULL, next_evaluation INTEGER,
                    PRIMARY KEY(candidate,attempt), UNIQUE(candidate,objective)
                );
                CREATE TABLE IF NOT EXISTS skill_package_sample_repairs (
                    candidate INTEGER NOT NULL REFERENCES skill_package_candidates(id),
                    attempt INTEGER NOT NULL, evaluation INTEGER NOT NULL UNIQUE,
                    payload_digest TEXT NOT NULL, evidence TEXT NOT NULL, request TEXT NOT NULL,
                    next_evaluation INTEGER, PRIMARY KEY(candidate,attempt)
                );
                CREATE TABLE IF NOT EXISTS skill_package_candidate_history_files (
                    candidate INTEGER NOT NULL, attempt INTEGER NOT NULL, path TEXT NOT NULL,
                    content BLOB NOT NULL, digest TEXT NOT NULL,
                    PRIMARY KEY(candidate,attempt,path),
                    FOREIGN KEY(candidate,attempt) REFERENCES skill_package_candidate_history(candidate,attempt)
                );
                CREATE TABLE IF NOT EXISTS skill_package_revision_controls (
                    candidate INTEGER PRIMARY KEY REFERENCES skill_package_candidates(id),
                    state TEXT NOT NULL, authorized INTEGER NOT NULL, epoch INTEGER NOT NULL,
                    model_selection TEXT NOT NULL, call_limit INTEGER NOT NULL,
                    context_budget TEXT, error TEXT
                );
                CREATE TABLE IF NOT EXISTS skill_package_candidate_runs (
                    candidate INTEGER PRIMARY KEY REFERENCES skill_package_candidates(id),
                    model TEXT NOT NULL, call_limit INTEGER NOT NULL, review_model TEXT, plan_model TEXT
                );
                CREATE TABLE IF NOT EXISTS skill_package_plan_errors (
                    candidate INTEGER NOT NULL REFERENCES skill_package_candidates(id),
                    attempt INTEGER NOT NULL, error TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY(candidate,attempt)
                );
                CREATE TABLE IF NOT EXISTS skill_package_candidate_calls (
                    candidate INTEGER NOT NULL REFERENCES skill_package_candidates(id),
                    stage TEXT NOT NULL, attempt INTEGER NOT NULL,
                    request_digest TEXT NOT NULL, response TEXT,
                    PRIMARY KEY(candidate,stage,attempt)
                );
                CREATE TABLE IF NOT EXISTS skill_package_coverage_reviews (
                    candidate INTEGER NOT NULL REFERENCES skill_package_candidates(id),
                    attempt INTEGER NOT NULL, digest TEXT NOT NULL, rules_digest TEXT NOT NULL,
                    plan_digest TEXT NOT NULL, model TEXT NOT NULL, review TEXT NOT NULL,
                    PRIMARY KEY(candidate,attempt)
                );
                CREATE TABLE IF NOT EXISTS skill_project_rule_versions (
                    candidate INTEGER PRIMARY KEY REFERENCES skill_package_candidates(id),
                    project TEXT NOT NULL, skill TEXT NOT NULL, rules_digest TEXT NOT NULL,
                    checks TEXT NOT NULL, confirmation TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS project_rule_versions ON skill_project_rule_versions(project,skill,rules_digest);
                CREATE TABLE IF NOT EXISTS skill_package_candidate_reviews (
                    candidate INTEGER PRIMARY KEY REFERENCES skill_package_candidates(id),
                    digest TEXT NOT NULL, rules_digest TEXT NOT NULL, plan_digest TEXT NOT NULL,
                    model TEXT NOT NULL, review TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS skill_package_candidate_files (
                    candidate INTEGER NOT NULL REFERENCES skill_package_candidates(id),
                    path TEXT NOT NULL, content BLOB NOT NULL, digest TEXT NOT NULL,
                    PRIMARY KEY(candidate,path)
                );
            ''')
            db.execute('''INSERT OR IGNORE INTO skill_package_revision_lineage(candidate,root)
                SELECT id,id FROM skill_package_candidates''')
            candidate_columns = {row['name'] for row in db.execute('PRAGMA table_info(skill_package_candidates)')}
            if 'candidate_attempt' not in candidate_columns:
                db.execute('ALTER TABLE skill_package_candidates ADD COLUMN candidate_attempt INTEGER NOT NULL DEFAULT 1')
                db.execute("""UPDATE skill_package_candidates SET candidate_attempt=COALESCE(
                    (SELECT max(attempt) FROM skill_package_candidate_calls
                     WHERE candidate=skill_package_candidates.id AND stage='candidate'),1)""")
            db.execute("""UPDATE skill_package_candidate_calls SET stage='consistency:' ||
                (SELECT candidate_attempt FROM skill_package_candidates WHERE id=candidate)
                WHERE stage='consistency'""")
            control_columns = {row['name'] for row in db.execute('PRAGMA table_info(skill_package_revision_controls)')}
            if 'plan_only' not in control_columns:
                db.execute('ALTER TABLE skill_package_revision_controls ADD COLUMN plan_only INTEGER NOT NULL DEFAULT 0')
            columns = {row['name'] for row in db.execute('PRAGMA table_info(skill_package_candidate_runs)')}
            for column in ('review_model', 'plan_model'):
                if column not in columns:
                    db.execute(f'ALTER TABLE skill_package_candidate_runs ADD COLUMN {column} TEXT')

    def prepare(self, runtime, *, task_id, artifact_id, project_key, feedback, editable_paths, validation_plan=None, presentation_only=False, expected_revision=None, skill_version=None, include_file_review=False, method_revision=None):
        if not feedback.strip():
            raise StateConflict('个人 Skill 修订需要明确反馈')
        if one_off_feedback(feedback):
            raise StateConflict('这条反馈含有临时限制，未提交技能建议。想长期保留的做法可以单独告诉我。')
        artifact = runtime.read_artifact(task_id, artifact_id)
        project = sha256(project_key.encode()).hexdigest()
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            task = db.execute('SELECT * FROM runtime_tasks WHERE id=?', (task_id,)).fetchone()
            if (task is None or task['status'] != 'completed'
                    or task['project_digest'] != project or task['mode'] != 'interactive'):
                raise StateConflict('请选择同一项目下已完成的个人安装 Skill 任务')
            automatic = task['skill_scope'] is None and bool(artifact['loaded_skills'])
            if task['skill_scope'] != 'installed' and not automatic:
                raise StateConflict('请选择同一项目下已完成的个人安装 Skill 任务')
            completed = db.execute('''SELECT 1 FROM runtime_sessions s
                JOIN runtime_model_calls c ON c.session_id=s.id
                WHERE s.id=? AND s.task_id=? AND s.status='completed' AND c.status='completed' ''',
                (artifact['session_id'], task_id)).fetchone()
            if completed is None:
                raise StateConflict('关联产物须来自已完成的正式模型任务')
            parent = task['skill_version']
            model_catalog = None
            loaded = {record['version']: record for record in artifact['loaded_skills']}
            if automatic:
                if skill_version is None and len(loaded) != 1:
                    raise StateConflict('产物关联多个 Skill，请用 --skill-version 指定修订目标')
                parent = skill_version or next(iter(loaded))
                if parent not in loaded:
                    raise StateConflict('修订目标必须是该产物实际加载的 Skill 版本')
                catalog = runtime.skill_catalog(task_id, db=db)
                if parent not in {entry['version'] for entry in catalog.values()} or any(
                        not {'digest', 'rules_digest'} <= entry.keys() for entry in catalog.values()):
                    raise StateConflict('模型按需加载任务缺少完整的原始 Skill 目录或规则摘要，无法重建对照')
                model_catalog = list(catalog.items())
            elif skill_version is not None and skill_version != parent:
                raise StateConflict('修订目标必须是该任务固定的 Skill 版本')
            evidence = None
            if method_revision is not None:
                from ..rsi.practices import require_practice
                evidence = require_practice(db, project, method_revision, task_id, artifact_id, parent, feedback)

            def record_submission(number):
                if evidence:
                    inserted = db.execute('INSERT INTO skill_practice_receipts(evidence,candidate) VALUES (?,?) '
                               'ON CONFLICT(evidence) DO NOTHING', (evidence, number))
                    saved = db.execute('SELECT candidate FROM skill_practice_receipts WHERE evidence=?',
                                       (evidence,)).fetchone()[0]
                    if saved != number:
                        raise StateConflict(f'这条做法已提交为技能建议 #{saved}，请先查看该建议。')
                    if inserted.rowcount:
                        record_source(db, evidence)
                    elif not db.execute('SELECT 1 FROM skill_practice_sources WHERE evidence=?', (evidence,)).fetchone():
                        raise StateConflict('请先说“查看记忆建议”，核对旧建议来源。')
                return number

            require_personal(db, parent)
            if artifact['kind'] not in ('runtime_response', 'runtime_file') or (not automatic and artifact['skill_version'] != parent):
                raise StateConflict('反馈须关联同版本的助手回复或已核验文件')
            item = self.library._detail(db, parent)
            if item['source']['kind'] == 'rsi_candidate' and item['publication'] is None:
                raise StateConflict('试用候选的反馈必须归入原修订，不能新建修订重置轮次或额度')
            if item['removed_at'] is not None or item['status'] == 'rejected' or item['acceptance_rules'] is None:
                raise StateConflict('个人包不可用或尚未登记冻结验收规则')
            self.library.check_rule_source(db, parent)
            package = self.library._snapshot(db, parent, item['digest'])
            rules = db.execute('SELECT content,digest FROM skill_acceptance_rules WHERE version=?', (parent,)).fetchone()
            if automatic:
                expected = {'version': parent, 'digest': item['digest'], 'rules_digest': rules['digest']}
                grant = loaded[parent] == expected and any(
                    all(entry[key] == value for key, value in expected.items()) for _, entry in model_catalog)
            else:
                grant = db.execute('''SELECT 1 FROM runtime_events WHERE task_id=?
                AND type IN ('skill_trial_authorized','installed_skill_selected')
                AND json_extract(detail,'$.version')=? AND json_extract(detail,'$.digest')=?
                AND json_extract(detail,'$.rules_digest')=?''',
                (task_id, parent, item['digest'], rules['digest'])).fetchone() is not None
            if not grant:
                raise StateConflict('原任务未冻结当前包与验收规则')
            binding = db.execute('SELECT version FROM installed_skill_bindings WHERE project_digest=? AND skill_id=?',
                                 (project, item['skill_id'])).fetchone()
            bound_version = binding['version'] if binding else None
            if bound_version not in (None, parent):
                raise StateConflict('项目已改用其他版本，不能沿用旧任务修订')
            if automatic and bound_version != parent:
                raise StateConflict('项目已停用原来按需加载的 Skill 版本')
            documents = editable_documents(package, editable_paths)
            rule_text = rules['content'].decode('utf-8')
            additions = self._project_checks(db, project, item['skill_id'], rules['digest'])
            if additions:
                rule_text += '\n\n用户确认的本项目补充验收要求：\n' + '\n'.join(additions)
            permission = db.execute('SELECT * FROM runtime_permissions WHERE task_id=?', (task_id,)).fetchone()
            execution_limit = 1 if permission['skill_scripts'] else PACKAGE_COMPARISON_MAX_CASES
            plan = (self._plan(validation_plan, package, sorted(documents), feedback, rule_text,
                               execution_limit=1 if permission['skill_scripts'] else None, require_delivery_heading_evidence=True)
                    if validation_plan is not None else None)
            cutoff = artifact['created_at']
            final_call = db.execute('''SELECT id FROM runtime_model_calls WHERE session_id=?
                AND finished_at<=? ORDER BY id DESC LIMIT 1''', (artifact['session_id'], cutoff)).fetchone()
            if final_call is not None:
                origin_call = final_call['id']
                while parent_call := db.execute('SELECT source_call_id FROM runtime_output_continuations WHERE target_call_id=?',
                                                (origin_call,)).fetchone():
                    origin_call = parent_call['source_call_id']
                if origin_call != final_call['id']:
                    cutoff = db.execute('SELECT started_at FROM runtime_model_calls WHERE id=?', (origin_call,)).fetchone()[0]
            boundary = db.execute('''SELECT max(id) FROM runtime_messages WHERE session_id=?
                AND created_at<=? AND role IN ('user','confirmation')''',
                (artifact['session_id'], cutoff)).fetchone()[0]
            context_rows = db.execute('''SELECT role,content,input_text,name,tool_call_id FROM runtime_messages
                WHERE session_id=? AND id<=? ORDER BY id''', (artifact['session_id'], boundary)).fetchall()
            skill_prefix = runtime_skill_prompt(parent, package.document.markdown)
            reference_prefix = runtime_skill_reference_prompt(parent, package.document.metadata)
            indexed_prefix = runtime_skill_reference_prompt(parent, package.document.metadata,
                raw_document=next(file.content.decode('utf-8') for file in package.files if file.path == 'SKILL.md'))
            resource_root = Path(self.store.path).resolve().parent / 'skill-resources' / package.digest
            resource_hint = runtime_skill_resources_prompt(resource_root)
            inline_prefix = runtime_skill_prompt(parent, INLINE_SKILL_INSTRUCTIONS)
            inline_resources = None
            deferred_digest = runtime.skill_invocation_digest(task_id, db=db)
            deferred_slot = None
            replay_context = []
            for message in context_rows:
                content = message['content']
                if (deferred_digest is not None and message['role'] == 'system'
                        and content.startswith(runtime_skill_prompt(parent, '当前 Skill 使用独立调用正文 '))):
                    deferred_slot = {'role': 'system', 'kind': 'skill', 'navigation': 'invocation-v1'}
                    original_instructions = content
                    replay_context.append(deferred_slot)
                    continue
                if message['role'] == 'user' and deferred_slot is not None:
                    document = package.document
                    invocation, rendered = self._freeze_invocation(
                        message, document, project_key, artifact['session_id'], resource_root,
                        matches=lambda body: sha256(body.encode()).hexdigest() == deferred_digest,
                        mismatch='原显式 Skill 长正文与冻结调用摘要不匹配')
                    original_path = resource_root.parent.parent / 'skill-invocations' / (deferred_digest + '.md')
                    reads = json.loads(permission['read_files']) if permission['read_files'] is not None else None
                    roots = json.loads(permission['read_roots'])
                    if ('document.read' not in json.loads(permission['capabilities'])
                            or ((reads is not None or roots) and str(original_path) not in (reads or ())
                                and not any(original_path.is_relative_to(root) for root in roots))):
                        raise StateConflict('原显式 Skill 长正文没有冻结的文件读取范围')
                    prompt = runtime_skill_reference_prompt(parent, document.metadata, raw_document=document.markdown,
                        invocation_path=original_path, invocation=rendered)
                    if not original_instructions.startswith(prompt) or not original_instructions.endswith(resource_hint):
                        raise StateConflict('原显式 Skill 长正文的章节索引或资源记录不匹配')
                    deferred_slot.update(invocation=invocation, digest=deferred_digest,
                                         suffix=original_instructions[len(prompt):].removesuffix(resource_hint))
                    deferred_slot = None
                if message['role'] == 'system' and content.startswith(inline_prefix):
                    inline_resources = content.endswith(resource_hint)
                    if inline_resources:
                        content = content[:-len(resource_hint)]
                if message['role'] == 'user' and inline_resources is not None:
                    replay_context.append(self._freeze_inline_invocation(
                        message, package.document, project_key, artifact['session_id'],
                        resource_root if inline_resources else None))
                    inline_resources = None
                    continue
                prefix = next((value for value in (skill_prefix, reference_prefix, indexed_prefix)
                               if message['role'] == 'system' and content.startswith(value)), None)
                if prefix is not None:
                    suffix = content[len(prefix):].removesuffix(resource_hint)
                    slot = {'role': message['role'], 'kind': 'skill', 'suffix': suffix}
                    if prefix in (reference_prefix, indexed_prefix):
                        slot['deferred'] = True
                        if prefix == indexed_prefix:
                            slot['navigation'] = 'headings-v1'
                    replay_context.append(slot)
                else:
                    replay_context.append({'role': message['role'], 'kind': 'message', 'content': content,
                        'input_text': message['input_text'], 'name': message['name'], 'tool_call_id': message['tool_call_id']})
            if deferred_digest is not None and not any(item.get('digest') == deferred_digest for item in replay_context):
                raise StateConflict('原显式 Skill 长正文缺少可核验的调用消息')
            replay_conditions = {
                'goal': task['goal'],
                'context': replay_context,
                'scenario_review_format': 1,
                'model_selection': json.loads(task['model_selection']) if task['model_selection'] else None,
                'limits': {key: task[key] for key in (
                    'model_call_limit', 'tool_call_limit', 'tool_proposal_limit', 'context_chars_limit')},
                'tool_scope': {**{key: json.loads(permission[key]) if permission[key] is not None else None
                               for key in ('capabilities', 'read_files', 'read_roots', 'write_roots')},
                               'skill_scripts': bool(permission['skill_scripts'])},
            }
            if automatic:
                replay_conditions['model_skill_catalog'] = model_catalog
                replay_conditions['model_skill_review_resources'] = 3
                replay_conditions['model_skill_session_id'] = artifact['session_id']
                project_root = runtime.skill_project_root(task_id, db=db)
                if project_root is not None:
                    replay_conditions['model_skill_project_root'] = project_root
                if any(message['role'] == 'tool' for message in replay_context):
                    calls = db.execute('''SELECT status,started_at,model_selection FROM runtime_model_calls
                        WHERE session_id=? AND id<=? ORDER BY id''',
                        (artifact['session_id'], final_call['id'] if final_call else 0)).fetchall()
                    user_turns = [index for index, message in enumerate(replay_context) if message['role'] == 'user']
                    grant_covers_turns = permission['state'] == 'declared' or (
                        permission['state'] == 'authorized' and permission['expires_at'] is not None
                        and datetime.fromisoformat(permission['expires_at']) >= datetime.fromisoformat(artifact['created_at']))
                    if permission['state'] == 'revoked':
                        replay_conditions['model_skill_history_blocker'] = 'permission_revoked'
                    elif not grant_covers_turns or (calls and permission['updated_at'] > calls[0]['started_at']):
                        replay_conditions['model_skill_history_blocker'] = 'permission_history'
                    else:
                        context_changed = db.execute("""SELECT 1 FROM runtime_events WHERE session_id=?
                            AND created_at<=? AND (type IN (
                                'context_compacted','context_summary_started','output_continuation_completed',
                                'pi_context_rebuilt')
                            OR (type='pi_context_compacted' AND (
                                json_extract(detail,'$.json_chars_before') IS NOT json_extract(detail,'$.json_chars')
                                OR json_extract(detail,'$.utf8_bytes_before') IS NOT json_extract(detail,'$.utf8_bytes'))))""",
                            (artifact['session_id'], cutoff)).fetchone()
                        if context_changed:
                            replay_conditions['model_skill_history_blocker'] = 'context_changed'
                        elif (not task['previous_task_id'] and 2 <= len(user_turns) <= 8 and len(calls) == len(user_turns)
                                and all(call['status'] == 'completed' and call['model_selection'] == task['model_selection'] for call in calls)
                                and all(message['role'] == 'system' for message in replay_context[:user_turns[0]])
                                and all(message['role'] in {'user', 'assistant', 'tool'} and message['input_text'] is None
                                        for message in replay_context[user_turns[0]:])):
                            replay_conditions['model_skill_user_turns'] = user_turns
                            replay_conditions['model_skill_review_dialogue'] = 1
            if replay_conditions['tool_scope']['skill_scripts']:
                from .script_evidence import freeze_script_evidence

                replay_conditions['script_evidence'] = freeze_script_evidence(db, artifact, boundary_message_id=boundary)
            if additions:
                replay_conditions['project_checks'] = additions
            replay_digest = sha256(json.dumps(replay_conditions, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            inputs = {'parent_digest': package.digest, 'rules_digest': rules['digest'], 'rules': rule_text,
                      'project_digest': project, 'bound_version': bound_version,
                      'feedback': feedback, 'editable_paths': sorted(documents),
                      'presentation_only': presentation_only, 'coverage_review_enabled': True, 'coverage_review_version': 1,
                      'plan_execution_limit': execution_limit,
                      'revision_guidance_version': 9,
                      'plan_prompt_version': 9, 'review_prompt_version': 6,
                      'replay_conditions': replay_conditions, 'replay_conditions_digest': replay_digest,
                      'validation_plan': plan, 'model_selection': json.loads(task['model_selection']) if task['model_selection'] else None,
                      'origin': {key: artifact[key] for key in ('task_id', 'session_id', 'attempt_id', 'kind', 'content')},
                      'artifact_id': artifact_id, 'goal_sha256': sha256(task['goal'].encode()).hexdigest(),
                      'content_sha256': sha256(artifact['content'].encode()).hexdigest()}
            self._check_preferences(task, inputs)
            if include_file_review:
                if artifact['kind'] != 'runtime_file' or not task['observation_scope']:
                    raise StateConflict('请选择有独立审查记录的冻结文件')
                try:
                    review = runtime.saved_file_review(task_id, artifact_id, task['observation_scope'], db=db)
                except KeyError as error:
                    raise StateConflict('所选文件没有已保存的独立审查') from error
                if review['file_sha256'] != inputs['content_sha256']:
                    raise StateConflict('独立审查记录与交付文件摘要不匹配')
            request_inputs = {key: value for key, value in inputs.items() if key not in {'validation_plan', 'replay_conditions', 'replay_conditions_digest', 'presentation_only', 'coverage_review_enabled', 'coverage_review_version', 'plan_execution_limit', 'revision_guidance_version', 'plan_prompt_version',
                                                                      'review_prompt_version'}}
            if expected_revision is not None:
                request_inputs['expected_revision'] = expected_revision
                inputs['expected_revision'] = expected_revision
            request_digest = sha256((parent + '\n' + json.dumps(request_inputs, ensure_ascii=False, sort_keys=True)).encode()).hexdigest()
            if include_file_review:
                inputs['origin'] = inputs['origin'] | {'file_review': {key: review[key] for key in (
                    'verdict', 'findings', 'file_sha256', 'evidence_sha256')}}

            existing = db.execute('SELECT id,inputs FROM skill_package_candidates WHERE request_digest=?', (request_digest,)).fetchone()
            if existing:
                saved_inputs = json.loads(existing['inputs'])
                if bool(saved_inputs['origin'].get('file_review')) != include_file_review:
                    raise StateConflict('同一反馈的文件审查证据已冻结，请使用原修订编号')
                if saved_inputs.get('requested_presentation_only', saved_inputs.get('presentation_only', False)) != presentation_only:
                    raise StateConflict('同一反馈的修订范围已冻结，不能切换范围另建请求绕过累计轮次')
                if plan is not None and saved_inputs['validation_plan'] != plan:
                    raise StateConflict('同一反馈的验收计划已冻结或等待正式规划，不能另建请求绕过')
                return record_submission(existing['id'])
            if plan is not None:
                inputs['validation_plan'] = self._plan(plan, package, sorted(documents), feedback, rule_text,
                                                       execution_limit=PACKAGE_COMPARISON_MAX_CASES, require_delivery_heading_evidence=True,
                                                       require_quoted_line_prefix_checks=True)
            pending = list(db.execute('''SELECT c.*,l.root FROM skill_package_candidates c
                JOIN skill_installations i ON i.version=c.parent
                JOIN skill_package_revision_lineage l ON l.candidate=c.id
                LEFT JOIN skill_package_releases p ON p.candidate=c.id
                LEFT JOIN skill_package_revision_controls r ON r.candidate=c.id
                WHERE json_extract(c.inputs,'$.project_digest')=? AND i.skill_id=?
                AND l.superseded_by IS NULL AND p.candidate IS NULL
                AND COALESCE(r.state,'')!='no_change_required'
                AND NOT EXISTS (SELECT 1 FROM skill_package_coverage_reviews v WHERE v.candidate=c.id
                    AND json_extract(v.review,'$.verdict')='pass') ORDER BY c.id''', (project, item['skill_id'])))
            if expected_revision is not None:
                if not pending or pending[-1]['id'] != expected_revision:
                    raise StateConflict('当前待发布修订已变化，请查询最新编号后再提交；未修改任何反馈')
                latest = json.loads(pending[-1]['inputs'])
                if (latest.get('feedback_history', [latest['feedback']])[-1] == feedback
                        and latest['artifact_id'] == artifact_id and latest['origin']['task_id'] == task_id
                        and latest['editable_paths'] == inputs['editable_paths']
                        and latest.get('requested_presentation_only', latest.get('presentation_only', False)) == presentation_only):
                    if bool(latest['origin'].get('file_review')) != include_file_review:
                        raise StateConflict('同一反馈的文件审查证据已冻结，请使用原修订编号')
                    return record_submission(pending[-1]['id'])
            roots = {row['root'] for row in pending}
            history = []
            if pending:
                for previous in pending:
                    old = json.loads(previous['inputs'])
                    if (previous['parent'] != parent and old['rules_digest'] != inputs['rules_digest']
                            and self.library.is_current_local(db, parent)):
                        # 新标准须有重新执行的成果。沿用旧周期的预算和轮次，旧反馈不自动转成新规则。
                        continue
                    if (previous['parent'] != parent or any(old[key] != inputs[key] for key in (
                            'parent_digest', 'rules_digest', 'bound_version', 'editable_paths', 'model_selection'))):
                        raise StateConflict('待发布反馈的冻结基线、模型、规则或编辑范围不兼容，不能另开周期绕过')
                marks = ','.join('?' for _ in roots)
                excluded = set().union(*(invalid_practices(db, root, project) for root in roots))
                for previous in pending:
                    excluded.update(json.loads(previous['inputs']).get('excluded_practices', ()))
                if excluded:
                    inputs['excluded_practices'] = sorted(excluded)
                prior_requests = db.execute(f'''SELECT c.id,c.inputs,c.parent FROM skill_package_candidates c
                    JOIN skill_package_revision_lineage l ON l.candidate=c.id
                    WHERE l.root IN ({marks}) ORDER BY c.id''', tuple(roots))
                for prior_request in prior_requests:
                    if prior_request['id'] in excluded or prior_request['parent'] != parent:
                        continue
                    prior_inputs = json.loads(prior_request['inputs'])
                    entry = prior_inputs.get('feedback_history', [prior_inputs['feedback']])[-1]
                    if not history or history[-1] != entry:
                        history.append(entry)
                prior_limits = {record['call_limit'] for table in ('skill_package_revision_controls', 'skill_package_candidate_runs')
                                for record in db.execute(f'''SELECT r.call_limit FROM {table} r
                                    JOIN skill_package_revision_lineage l ON l.candidate=r.candidate
                                    WHERE l.root IN ({marks})''', tuple(roots))}
                if len(prior_limits) > 1:
                    raise StateConflict('存量待发布修订的冻结额度不一致，不能静默合并或重置')
                used = db.execute(f'''SELECT count(*) FROM skill_package_candidate_calls c
                    JOIN skill_package_revision_lineage l ON l.candidate=c.candidate
                    WHERE l.root IN ({marks}) AND c.stage='candidate' ''', tuple(roots)).fetchone()[0]
                if used >= SKILL_REPAIR_MAX_ROUNDS:
                    raise StateConflict('同一修订周期的三轮候选提议已耗尽，追加反馈不能重置')
            if not history or history[-1] != feedback:
                history.append(feedback)
            inputs['feedback_history'] = history
            inputs['requested_presentation_only'] = presentation_only
            if pending:
                previous = pending[-1]
                previous_inputs = json.loads(previous['inputs'])
                if not excluded and previous_inputs['origin']['task_id'] == task_id and previous_inputs['artifact_id'] == artifact_id:
                    revision = previous['id']
                    review = db.execute('SELECT review FROM skill_package_candidate_reviews WHERE candidate=?',
                                        (revision,)).fetchone()
                    if review:
                        result = json.loads(review['review'])
                        if result['verdict'] == 'clarify':
                            inputs['prior_review_clarification'] = {'revision': revision, 'findings': result['findings']}
                    elif (previous_inputs['validation_plan'] is None
                          and (findings := self._plan_clarification(db, revision))):
                        inputs['prior_plan_clarification'] = {'revision': revision, 'findings': findings}
                inputs['feedback'] = '\n\n'.join(f'第 {index} 次明确反馈：\n{text}' for index, text in enumerate(history, 1))
                inputs['presentation_only'] = presentation_only and all(json.loads(row['inputs']).get('presentation_only', False) for row in pending)
                inputs['validation_plan'] = (self._plan(validation_plan, package, sorted(documents), history, rule_text,
                                                       execution_limit=PACKAGE_COMPARISON_MAX_CASES, require_delivery_heading_evidence=True,
                                                       require_quoted_line_prefix_checks=True)
                                             if validation_plan is not None else None)
            number = db.execute('INSERT INTO skill_package_candidates(request_digest,parent,inputs) VALUES (?,?,?)',
                (request_digest, parent, json.dumps(inputs, ensure_ascii=False, sort_keys=True))).lastrowid
            from ..rsi.weekly import record_feedback
            record_feedback(db, number, project, parent, inputs['rules_digest'], feedback)
            root = min(roots) if roots else number
            db.execute('INSERT INTO skill_package_revision_lineage(candidate,root,previous) VALUES (?,?,?)',
                       (number, root, pending[-1]['id'] if pending else None))
            if pending:
                if len(roots) > 1:
                    added = db.execute(f"SELECT COALESCE(sum(calls),0) FROM dispatch_budget_additions WHERE kind='skill_package_revision' AND owner IN ({marks})", tuple(roots)).fetchone()[0]
                    db.execute(f"DELETE FROM dispatch_budget_additions WHERE kind='skill_package_revision' AND owner IN ({marks})", tuple(roots))
                    self.store.add_dispatch_budget(db, 'skill_package_revision', root, added)
                db.execute(f'UPDATE skill_package_revision_lineage SET root=? WHERE root IN ({marks})', (root, *roots))
                for previous in pending:
                    db.execute('UPDATE skill_package_revision_lineage SET superseded_by=? WHERE candidate=?', (number, previous['id']))
                    db.execute("UPDATE skill_package_revision_controls SET state='superseded',authorized=0,epoch=epoch+1,error='feedback_updated' WHERE candidate=?", (previous['id'],))
            return record_submission(number)

    def revision_cycle(self, number, *, db=None):
        from contextlib import nullcontext
        with (self.store.session() if db is None else nullcontext(db)) as db:
            row = db.execute('SELECT * FROM skill_package_revision_lineage WHERE candidate=?', (number,)).fetchone()
            if row is None:
                raise KeyError(number)
            members = [item['candidate'] for item in db.execute('SELECT candidate FROM skill_package_revision_lineage WHERE root=? ORDER BY candidate', (row['root'],))]
            calls = [dict(call) for call in db.execute('''SELECT m.* FROM model_calls m
                JOIN skill_package_revision_lineage l ON l.candidate=m.owner
                WHERE m.kind='skill_package_revision' AND l.root=? ORDER BY m.id''', (row['root'],))]
            rounds = db.execute('''SELECT count(*) FROM skill_package_candidate_calls c
                JOIN skill_package_revision_lineage l ON l.candidate=c.candidate
                WHERE l.root=? AND c.stage='candidate' ''', (row['root'],)).fetchone()[0]
            return dict(row) | {'members': members, 'candidate_rounds_used': rounds, 'usage': self.store.call_usage(calls)}

    def require_cycle_budget(self, db, number, call_limit, *, candidate_proposal=False):
        from ..persistence.database import DispatchBudgetReached
        cycle = self.revision_cycle(number, db=db)
        if candidate_proposal and cycle['candidate_rounds_used'] >= SKILL_REPAIR_MAX_ROUNDS:
            raise SkillPatchError('同一修订周期的三轮候选提议已耗尽，不能通过反馈重置')
        extra = db.execute("SELECT calls FROM dispatch_budget_additions WHERE kind='skill_package_revision' AND owner=?", (cycle['root'],)).fetchone()
        if cycle['usage']['attempted_dispatches'] >= call_limit + (extra['calls'] if extra else 0):
            raise DispatchBudgetReached('dispatch_budget_exhausted', 'Skill package revision cycle')
        return cycle['root']

    def revision_budget(self, number, *, db):
        cycle = self.revision_cycle(number, db=db)
        base = db.execute("""SELECT r.call_limit FROM skill_package_revision_controls r
            JOIN skill_package_revision_lineage l ON l.candidate=r.candidate
            WHERE l.root=? ORDER BY r.candidate LIMIT 1""", (cycle['root'],)).fetchone()
        extra = db.execute("SELECT calls FROM dispatch_budget_additions WHERE kind='skill_package_revision' AND owner=?",
                           (cycle['root'],)).fetchone()
        added = extra['calls'] if extra else 0
        return {'base_limit': base['call_limit'] if base else None, 'additional_calls': added,
                'total_limit': base['call_limit'] + added if base else None,
                'used': cycle['usage']['attempted_dispatches']}

    def budget_history(self, number, *, db):
        cycle = self.revision_cycle(number, db=db)
        entries = [dict(row) for row in db.execute("""SELECT b.* FROM skill_package_budget_changes b
            JOIN skill_package_revision_lineage l ON l.candidate=b.candidate
            WHERE l.root=? ORDER BY b.id""", (cycle['root'],))]
        budget = self.revision_budget(number, db=db)
        return {'changes': entries,
                'unrecorded_additional_calls': budget['additional_calls'] - sum(row['added_calls'] for row in entries)}

    def extend_budget(self, number, *, expected_total, total_limit):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            self._baseline(db, number)
            control = db.execute('SELECT state,error FROM skill_package_revision_controls WHERE candidate=?', (number,)).fetchone()
            budget = self.revision_budget(number, db=db)
            revoked_at_limit = (control is not None and control['state'] == 'revoked'
                                and control['error'] == 'dispatch_budget_exhausted')
            if control is None or (control['state'] != 'waiting' and not revoked_at_limit):
                raise StateConflict('仅可为等待中的修订或因派发额度耗尽而停止后撤权的修订追加额度')
            if total_limit <= expected_total:
                raise StateConflict('目标总额须大于期望当前总额')
            if budget['total_limit'] == total_limit:
                receipt = db.execute('SELECT 1 FROM skill_package_budget_changes WHERE candidate=? AND expected_total=? AND total_limit=?',
                                     (number, expected_total, total_limit)).fetchone()
                if receipt is None:
                    raise StateConflict('总额虽相同但没有对应追加回执，请查询原操作；不能推定请求已执行')
                return budget
            if budget['total_limit'] != expected_total:
                raise StateConflict('修订总额度已变化，请查询当前值后重提')
            if budget['used'] < budget['total_limit']:
                raise StateConflict('当前修订派发额度尚未用完，无需追加')
            root = self.revision_cycle(number, db=db)['root']
            self.store.add_dispatch_budget(db, 'skill_package_revision', root, total_limit - expected_total)
            db.execute('INSERT INTO skill_package_budget_changes(candidate,expected_total,total_limit,added_calls) VALUES (?,?,?,?)',
                       (number, expected_total, total_limit, total_limit - expected_total))
            return self.revision_budget(number, db=db)

    @staticmethod
    def _plan(value, package, editable_paths, feedback, rules, *, execution_limit=None, require_delivery_heading_evidence=False,
              require_quoted_line_prefix_checks=False):
        documents = editable_documents(package, editable_paths)
        baseline = '\n'.join(f'{path}\n{body}' for path, body in documents.items())
        try:
            plan = SkillValidationPlan.model_validate(value, context={
                'feedback': feedback if isinstance(feedback, list) else [feedback], 'baseline': baseline,
                'approved_workflow_requirements': rules, 'max_execution_groups': execution_limit,
                'require_delivery_heading_evidence': require_delivery_heading_evidence,
                'require_quoted_line_prefix_checks': require_quoted_line_prefix_checks})
        except ValidationError as error:
            details = '；'.join(str(item.get('ctx', {}).get('error', item['msg']))
                               for item in error.errors(include_input=False, include_url=False)[:8])
            raise StateConflict('包修订验收计划必须关联冻结反馈、基线与规则：' + details) from error
        if plan.verdict != 'pass':
            raise StateConflict('验收计划尚待澄清，不能生成候选')
        return plan.model_dump()

    def freeze_plan(self, number, value, *, authorize):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            authorize(db)
            row, inputs, package = self._baseline(db, number)
            plan = self._plan(value, package, inputs['editable_paths'], inputs.get('feedback_history', [inputs['feedback']]), inputs['rules'],
                              execution_limit=inputs.get('plan_execution_limit'),
                              require_delivery_heading_evidence=inputs.get('plan_prompt_version', 0) >= 3,
                              require_quoted_line_prefix_checks=inputs.get('plan_prompt_version', 0) >= 8)
            if inputs['validation_plan'] is not None and inputs['validation_plan'] != plan:
                raise StateConflict('验收计划已冻结，不能覆盖')
            if row['candidate_digest'] is not None and inputs['validation_plan'] is None:
                raise StateConflict('不能在候选生成后补写验收计划')
            inputs['validation_plan'] = plan
            db.execute('UPDATE skill_package_candidates SET inputs=? WHERE id=?',
                       (json.dumps(inputs, ensure_ascii=False, sort_keys=True), number))
            return plan

    @staticmethod
    def _project_checks(db, project, skill, digest):
        rows = db.execute("""SELECT checks FROM skill_project_rule_versions
            WHERE project=? AND skill=? AND rules_digest=? ORDER BY candidate""", (project, skill, digest))
        return list(dict.fromkeys(text for row in rows for text in json.loads(row['checks'])))

    def _rule_proposal(self, db, row, inputs):
        number = row['id']
        if db.execute('SELECT 1 FROM skill_project_rule_versions WHERE candidate=?', (number,)).fetchone():
            return {'checks_saved': True}
        review = db.execute('SELECT * FROM skill_package_candidate_reviews WHERE candidate=?', (number,)).fetchone()
        plan = inputs.get('validation_plan')
        if (not plan or not review or json.loads(review['review'])['verdict'] != 'pass'
                or review['digest'] != row['candidate_digest'] or review['rules_digest'] != inputs['rules_digest']
                or review['plan_digest'] != sha256(json.dumps(plan, ensure_ascii=False, sort_keys=True).encode()).hexdigest()):
            return {}
        checks = list(dict.fromkeys(' '.join(case['condition'].split()) for case in plan['validation_cases']
            if any(ref['source'] == 'feedback' for ref in case['sources']) and case['condition'] not in inputs['rules']))
        if not checks:
            return {}
        stamp = [number, inputs['project_digest'], review['digest'], review['rules_digest'], review['plan_digest'], checks]
        return {'suggested_checks': checks, 'checks_confirmation': sha256(json.dumps(stamp).encode()).hexdigest()}

    def confirm_checks(self, number, project_key, confirmation):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row, inputs, _ = self._baseline(db, number, confirming_checks=True)
            if sha256(project_key.encode()).hexdigest() != inputs['project_digest']:
                raise StateConflict('这次改进属于其他项目。')
            proposal = self._rule_proposal(db, row, inputs)
            if not confirmation or proposal.get('checks_confirmation') != confirmation:
                raise StateConflict('条目已经保存或内容有变化，请重新查看这次改进。')
            skill = db.execute('SELECT skill_id FROM skill_installations WHERE version=?', (row['parent'],)).fetchone()[0]
            db.execute('''INSERT INTO skill_project_rule_versions(candidate,project,skill,rules_digest,checks,confirmation)
                VALUES (?,?,?,?,?,?)''', (number, inputs['project_digest'], skill, inputs['rules_digest'],
                json.dumps(proposal['suggested_checks'], ensure_ascii=False), confirmation))
            return {'saved': True}

    def status(self, number):
        from ..observability.diagnostics import package_output_diagnostic

        with self.store.session() as db:
            row = db.execute('SELECT * FROM skill_package_candidates WHERE id=?', (number,)).fetchone()
            if row is None:
                raise KeyError(number)
            inputs = json.loads(row['inputs'])
            review = db.execute('SELECT review FROM skill_package_candidate_reviews WHERE candidate=?', (number,)).fetchone()
            state = ('reviewed' if review else 'candidate_saved' if row['candidate_digest'] else
                     'planned' if inputs['validation_plan'] is not None else 'prepared')
            control = db.execute('SELECT state,authorized,epoch,call_limit,error,plan_only,context_budget FROM skill_package_revision_controls WHERE candidate=?', (number,)).fetchone()
            execution = dict(control) if control else None
            if execution and (notice := interruption_notice(db, number, execution['state'], execution['error'])):
                execution['interruption_notice'] = notice
            if digest := self._generation_digest(db, number, control):
                execution['generation_digest'] = digest
            if digest := self._resume_digest(db, number, control):
                execution['resume_digest'] = digest
            frozen_budget = execution.pop('context_budget') if execution is not None else None
            coverage_history = [{'attempt': item['attempt'], 'review': json.loads(item['review'])}
                                for item in db.execute('''SELECT attempt,review FROM skill_package_coverage_reviews
                                    WHERE candidate=? ORDER BY attempt''', (number,))]
            coverage = coverage_history[-1]['review'] if coverage_history else None
            if coverage and coverage['verdict'] == 'pass':
                state = 'no_change_required'
            publication = db.execute('SELECT * FROM skill_package_releases WHERE candidate=?', (number,)).fetchone()
            cycle = self.revision_cycle(number, db=db)
            conditions = inputs.get('replay_conditions') or {}
            scope = conditions.get('tool_scope', {})
            blocked = (not publication and not cycle['superseded_by'] and
                       invalid_practices(db, cycle['root'], inputs['project_digest']).difference(inputs.get('excluded_practices', ())))
            notices = {'practice_notice': PRACTICE_NOTICE} if blocked else {}
            if not publication and not cycle['superseded_by']:
                try:
                    self.library.check_rule_source(db, row['parent'])
                except StateConflict as error:
                    notices['rules_notice'] = str(error)
            if not notices and not cycle['superseded_by']:
                notices.update(self._rule_proposal(db, row, inputs))
            if conditions.get('project_checks'):
                notices['project_checks'] = conditions['project_checks']
            return {**notices, 'id': number, 'status': ('published' if publication else 'superseded'
                        if cycle['superseded_by'] is not None else state), 'execution': execution, 'parent': row['parent'],
                    'task_id': inputs['origin']['task_id'], 'artifact_id': inputs['artifact_id'],
                    'project_digest': inputs['project_digest'], 'editable_paths': inputs['editable_paths'],
                    'revision_model': (inputs.get('model_selection') or {}).get('model'),
                    'parent_digest': inputs['parent_digest'], 'rules_digest': inputs['rules_digest'],
                    'revision_cycle': cycle,
                    'holdout_text_only': bool(conditions) and not scope.get('skill_scripts') and
                        set(scope.get('capabilities', ())) <= {'document.read'},
                    'holdout_explicit_skill': frozen_skill_invocation(conditions.get('context', ())) is not None,
                    'holdout_window_closed': self.holdout_window_closed(db, row, cycle),
                    **saved_reflection(db, row, inputs),
                    'version_state': version_state(db, number),
                    'historical_recovery': [dict(item) for item in db.execute('''SELECT r.original,r.recovered,r.created_at
                        FROM skill_package_recoveries r JOIN skill_package_revision_lineage l ON l.candidate=r.recovered
                        WHERE l.root=?''', (cycle['root'],))],
                    'dispatch_budget': self.revision_budget(number, db=db),
                    'budget_history': self.budget_history(number, db=db),
                    **({'origin_file_review': {key: value for key, value in inputs['origin']['file_review'].items()
                                                if key != 'findings'}} if 'file_review' in inputs['origin'] else {}),
                    'candidate_readiness': self.candidate_readiness(number, db=db, inputs=inputs),
                    'feedback_history': inputs.get('feedback_history', [inputs['feedback']]),
                    'candidate_digest': row['candidate_digest'],
                    'replay_conditions_digest': inputs.get('replay_conditions_digest'),
                    'review': json.loads(review['review']) if review else None,
                    'sample_repairs': [dict(item) for item in db.execute(
                        'SELECT attempt,evaluation,next_evaluation FROM skill_package_sample_repairs WHERE candidate=? ORDER BY attempt', (number,))],
                    'coverage_review': coverage,
                    'coverage_review_history': coverage_history,
                    'candidate_started': db.execute(
                        "SELECT 1 FROM skill_package_candidate_calls WHERE candidate=? AND stage='candidate' LIMIT 1",
                        (number,)).fetchone() is not None,
                    'candidate_attempt': row['candidate_attempt'],
                    'candidate_rounds_used': cycle['candidate_rounds_used'],
                    'history': [dict(item) for item in db.execute(
                        'SELECT attempt,digest,review_model FROM skill_package_candidate_history WHERE candidate=? ORDER BY attempt', (number,))],
                    'usage': self.store.usage(db, 'skill_package_revision', number, reveal=True),
                    'output_diagnostic': package_output_diagnostic(db, number,
                        context_budget=json.loads(frozen_budget) if frozen_budget is not None else None),
                    'replay_materials_digest': (material['digest'] if (material := db.execute(
                        'SELECT digest FROM skill_package_replay_materials WHERE candidate=?', (number,)).fetchone()) else None),
                    'replay_adjacent_cases': len(self._replay_cases(db, number)),
                    'scenario_bindings': self.scenario_bindings(number, db=db),
                    'validation_plan': inputs['validation_plan'],
                    'plan_errors': [dict(item) for item in db.execute(
                        'SELECT attempt,error,created_at FROM skill_package_plan_errors WHERE candidate=? ORDER BY attempt', (number,))],
                    'presentation_only': inputs.get('presentation_only', False),
                    'published': publication is not None,
                    'publication': dict(publication) if publication else None,
                    'notice': '发布记录不代表当前仍在使用该版本；请核对项目绑定。' if publication else
                              '修订与对照通过不等于发布；发布须核对范围、预授权、真实覆盖材料及版本。'}

    def replay_conditions(self, number):
        """读取创建修订时冻结的对照条件；不授予工具权限或模型派发额度。"""
        with self.store.session() as db:
            _, inputs, _ = self._baseline(db, number)
            return self._frozen_replay_conditions(inputs)

    @staticmethod
    def _frozen_replay_conditions(inputs):
        conditions = inputs.get('replay_conditions')
        if conditions is None:
            raise StateConflict('旧修订未冻结对照条件，不能从当前配置补造历史评测依据')
        digest = sha256(json.dumps(conditions, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        if digest != inputs['replay_conditions_digest']:
            raise StateConflict('冻结对照条件摘要不匹配')
        return conditions

    def script_replay_evidence(self, number):
        from .script_evidence import read_script_evidence

        conditions = self.replay_conditions(number)
        if 'script_evidence' not in conditions:
            raise StateConflict('该修订未冻结原脚本证据，不从当前任务补录')
        with self.store.session() as db:
            _, inputs, _ = self._baseline(db, number)
            return read_script_evidence(db, inputs['origin'], conditions['script_evidence'])

    def script_replay_options(self, number):
        with self.store.session() as db:
            _, inputs, package = self._baseline(db, number)
            return self._script_replay_options(db, inputs, package)

    def _script_replay_options(self, db, inputs, package):
        from .script_evidence import read_script_evidence, script_replay_options, verify_script_reads

        frozen = self._frozen_replay_conditions(inputs).get('script_evidence')
        if frozen is None:
            raise StateConflict('该修订未冻结原脚本证据，不从当前任务补录')
        options = script_replay_options(read_script_evidence(db, inputs['origin'], frozen))
        root = Path(self.store.path).resolve().parent / 'skill-resources' / package.digest
        resource_files = {str(root / file.path): file.content for file in package.files}
        verify_script_reads(db, inputs['origin'], frozen, options, resource_files)
        return options

    def verified_script_replay_options(self, number):
        from ..adapters.pi.runner import WorkerError
        from ..artifacts.script_environment import ScriptEnvironmentCache, ScriptEnvironmentError
        from ..evaluation.read_replay import check_script_replay_environment
        from ..runtime.script_environment import script_launcher_identity

        conditions = self.replay_conditions(number)
        scope = conditions['tool_scope']
        options = self.script_replay_options(number)
        if scope['read_files'] is not None or scope['read_roots']:
            baseline = self.baseline(number)['package']
            root = Path(self.store.path).resolve().parent / 'skill-resources' / baseline.digest
            paths = [*options['input_paths'], *(str(root / file.path) for file in baseline.files)]
            if any(path not in (scope['read_files'] or ()) and
                   not any(Path(path).is_relative_to(allowed) for allowed in scope['read_roots']) for path in paths):
                raise StateConflict('脚本回放材料或包资源超出冻结读取范围')
        environment = options['script_environment']
        try:
            check_script_replay_environment(environment)
        except WorkerError as error:
            raise StateConflict(str(error)) from error
        binding = environment['script_runtime']
        try:
            if binding['launcher'] != script_launcher_identity():
                raise StateConflict('隔离执行器或内核身份已变化')
            cache = ScriptEnvironmentCache(Path(self.store.path).parent / 'script-environments')
            frozen = cache.load(binding['digest'])
            runtimes = binding['runtimes']
            required = {'/lib'}
            for runtime in runtimes:
                required.update((runtime['executable'], *runtime['libraries']))
            if not runtimes or not required.issubset(frozen.targets):
                raise StateConflict('冻结运行环境缺少脚本运行时或所需挂载')
        except (ScriptEnvironmentError, OSError, KeyError, TypeError) as error:
            raise StateConflict('无法复用原脚本运行环境') from error
        return options

    @staticmethod
    def _freeze_invocation(message, document, project_key, session_id, resource_root, *, matches, mismatch):
        arguments = message['input_text']
        if arguments is None:
            raise StateConflict('原显式 Skill 调用未保存参数，无法重建对照正文')
        project_root = None
        if '${CLAUDE_PROJECT_DIR}' in document.markdown or '${CLAUDE_PROJECT_DIR}' in arguments:
            directory = Path(project_key)
            if directory.is_absolute() and directory.is_dir():
                project_root = str(directory.resolve())
        for legacy in (False, True) if arguments and document.metadata.get('arguments') else (False,):
            rendered = render_runtime_skill(document.markdown, document.metadata, arguments,
                resource_root=resource_root, project_root=project_root, session_id=session_id,
                max_bytes=MAX_FILE_BYTES, legacy_missing_named=legacy)
            if rendered is None:
                raise StateConflict('原显式 Skill 调用正文超出文件上限')
            if matches(rendered.body):
                return {'arguments': arguments, 'session_id': session_id, 'project_root': project_root,
                        'has_resources': resource_root is not None, 'legacy_missing_named': legacy}, rendered
        raise StateConflict(mismatch)

    def _freeze_inline_invocation(self, message, document, project_key, session_id, resource_root):
        invocation, rendered = self._freeze_invocation(
            message, document, project_key, session_id, resource_root,
            matches=lambda body: message['content'].endswith(SKILL_INVOCATION_SEPARATOR + body),
            mismatch='原显式 Skill 调用正文与冻结包及参数不匹配，无法重建对照正文')
        return {'role': 'user', 'kind': 'skill_invocation', **invocation,
                'content': message['content'].removesuffix(SKILL_INVOCATION_SEPARATOR + rendered.body)}

    @staticmethod
    def _render_replay_invocation(document, invocation):
        rendered = render_runtime_skill(document.markdown, document.metadata, invocation['arguments'],
            resource_root='.skill' if invocation['has_resources'] else None, project_root=invocation['project_root'],
            session_id=invocation['session_id'], max_bytes=MAX_FILE_BYTES,
            legacy_missing_named=invocation.get('legacy_missing_named', True))
        if rendered is None:
            raise StateConflict('对照 Skill 调用正文超出文件上限')
        return rendered

    def replay_messages(self, number, package, *, invocation_files=None, replay_case=None):
        conditions = self.replay_conditions(number)
        context = conditions.get('context', [])
        if conditions.get('model_skill_catalog'):
            if turns := conditions.get('model_skill_user_turns'):
                context = context[:turns[0] + 1]
            elif any(message['role'] == 'tool' for message in context):
                raise StateConflict('原对话已有工具结果，无法安全地在两个分支中重新选择 Skill')
        elif sum(message['kind'] in {'skill', 'skill_invocation'} for message in context) != 1:
            raise StateConflict('原任务缺少唯一的冻结 Skill 槽位，不能推测人格或上下文')
        with self.store.session() as db:
            row, _, baseline = self._baseline(db, number)
            allowed = {baseline.digest}
            if row['candidate_digest'] is not None:
                allowed.add(self._candidate(db, number).digest)
            if package.digest not in allowed:
                raise StateConflict('对照上下文只能加载当前冻结的基线或候选包')
        if replay_case is not None:
            last = context[-1]
            context = [message for message in context[:-1] if message['role'] == 'system']
            overrides = {'arguments': replay_case.skill_arguments, 'session_id': None,
                         'project_root': None, 'legacy_missing_named': False}
            context = [message | {'invocation': message['invocation'] | overrides}
                       if message.get('navigation') == 'invocation-v1' else message for message in context]
            invocation = next((message for message in conditions['context'] if message['kind'] == 'skill_invocation'), last)
            context.append(invocation | overrides | {'content': replay_case.packet})
        document = package.document
        messages = []
        for message in context:
            if message['kind'] == 'skill_invocation':
                rendered = self._render_replay_invocation(document, message)
                content = message['content'] + SKILL_INVOCATION_SEPARATOR + rendered.body
            elif message['kind'] == 'skill':
                if message.get('navigation') == 'invocation-v1':
                    if invocation_files is None or any(item['role'] == 'tool' for item in context):
                        raise StateConflict('长正文对照需要隔离文件，原上下文也不能含可能带入旧正文的工具结果')
                    rendered = self._render_replay_invocation(document, message['invocation'])
                    invocation_files[REPLAY_INVOCATION_FILE] = rendered.body
                    prompt = runtime_skill_reference_prompt('评测冻结版本', document.metadata,
                        raw_document=document.markdown, invocation_path=Path(REPLAY_INVOCATION_FILE), invocation=rendered)
                elif message.get('deferred'):
                    raw = (next(file.content.decode('utf-8') for file in package.files if file.path == 'SKILL.md')
                           if message.get('navigation') == 'headings-v1' else None)
                    prompt = runtime_skill_reference_prompt('评测冻结版本', document.metadata, raw_document=raw)
                else:
                    prompt = runtime_skill_prompt('评测冻结版本', document.markdown)
                content = prompt + message['suffix']
            else:
                content = message['content']
            messages.append(Message(message['role'], content, message.get('name'), message.get('tool_call_id')))
        return messages

    def model_replay_options(self, number):
        conditions = self.replay_conditions(number)
        with self.store.session() as db:
            row, _, _ = self._baseline(db, number)
            entries = {}
            for name, entry in conditions['model_skill_catalog']:
                version = entry['version']
                item = self.library._detail(db, version)
                rules = item['acceptance_rules']
                if (item['removed_at'] is not None or item['status'] == 'rejected' or item['digest'] != entry['digest']
                        or (rules or {}).get('digest') != entry['rules_digest']):
                    raise StateConflict(f'原始目录中的 Skill {name} 的包或规则已变化')
                document = self.library._trial_document(db, version, item)
                entries[name] = {'package': self.library._disk_package(item['digest']),
                                 'rules': document['acceptance_rules']}
        return {'catalog': dict(conditions['model_skill_catalog']), 'entries': entries,
                'project_root': conditions.get('model_skill_project_root'),
                'session_id': conditions.get('model_skill_session_id'),
                'target_version': row['parent'], 'model_selection': conditions['model_selection'],
                'context_chars_limit': conditions['limits']['context_chars_limit'],
                'read_scope': conditions['tool_scope'] if 'document.read' in conditions['tool_scope']['capabilities'] else None,
                'source_resources': Path(self.store.path).resolve().parent / 'skill-resources'}

    @staticmethod
    def _plan_clarification(db, number):
        row = db.execute("""SELECT c.response, r.error FROM skill_package_candidate_calls c
            JOIN skill_package_revision_controls r ON r.candidate=c.candidate
            WHERE c.candidate=? AND c.stage='plan' AND r.error IS NOT NULL
            ORDER BY c.attempt DESC LIMIT 1""", (number,)).fetchone()
        if row is None or row['response'] is None:
            return None
        raw = row['response']
        try:
            response = json.loads(fence[1] if (fence := fenced_json(raw)) else raw)
            if not isinstance(response, dict) or response.get('verdict') != 'clarify':
                return None
            plan = SkillValidationPlan.model_validate({'verdict': 'clarify', 'findings': response.get('findings')})
        except (json.JSONDecodeError, ValidationError):
            return None
        # 详情中的错误由结构化规划通过校验后写入，原回包提供问题边界。
        return plan.findings if '；'.join(plan.findings) == row['error'] else None

    def attention(self):
        """当前安装包修订的待办；只读且不重复展示归档或发布记录。"""
        from ..observability.diagnostics import package_output_diagnostic

        with self.store.session() as db:
            db.execute('BEGIN')
            rows = db.execute("""SELECT c.id,c.inputs,r.state,r.error,r.call_limit,
                    json_extract(v.review,'$.verdict') AS review_verdict
                FROM skill_package_candidates c
                JOIN skill_package_revision_controls r ON r.candidate=c.id
                JOIN skill_package_revision_lineage l ON l.candidate=c.id
                LEFT JOIN skill_package_releases p ON p.candidate=c.id
                LEFT JOIN skill_package_candidate_reviews v ON v.candidate=c.id
                WHERE l.superseded_by IS NULL AND p.candidate IS NULL
                AND r.state IN ('planned','waiting','failed','reviewed') ORDER BY c.id""").fetchall()
            result = []
            for row in rows:
                number = row['id']
                inputs = json.loads(row['inputs'])
                readiness = self.candidate_readiness(number, db=db, inputs=inputs)
                inspect = f'skill-revision {number} --installed'
                budget = self.revision_budget(number, db=db)
                action = f'先用 {inspect} 查看当前阶段、审查与失败记录；不自动重试或发布。'
                if (row['state'] == 'waiting' and inputs['validation_plan'] is None
                        and self._plan_clarification(db, number)):
                    action = (f'用 {inspect} 查看规划需澄清的问题。明确范围后，用 revise-skill --installed '
                              f'--expected-revision {number} 对原任务和产物提交补充反馈。')
                elif row['error'] in (REPEATED_CANDIDATE, REPEATED_REGRESSION):
                    action = row['error']
                elif row['state'] == 'waiting' and row['error'] == 'output_limit':
                    diagnostic = package_output_diagnostic(db, number)
                    if diagnostic is not None:
                        action = diagnostic['summary'] + diagnostic['next_action']
                elif readiness['reason']:
                    action = readiness['notice']
                elif row['state'] == 'waiting' and budget['total_limit'] is not None and budget['used'] >= budget['total_limit']:
                    action = (f'派发额度已耗尽；明确追加时用 installed-skill-revision-budget {number} '
                              f'--expected-total {budget["total_limit"]} --total-limit 新总额；该操作不自动续跑。')
                elif row['state'] == 'planned':
                    action = (f'规划已完成；核对验证材料和场景后，用 run-installed-skill-revision {number} '
                              f'--allow-model-revision --call-limit {row["call_limit"]} 沿原额度继续。')
                elif row['state'] == 'reviewed':
                    if row['review_verdict'] == 'clarify':
                        action = (f'用 {inspect} 查看独立审查的问题。明确范围后，用 revise-skill --installed '
                                  f'--expected-revision {number} 对原任务和产物提交补充反馈。')
                    else:
                        action = f'用 {inspect} 核对独立审查结论及业务对照状态；reviewed 不等于已通过或已发布。'
                result.append({'type': 'installed_skill_revision', 'revision_id': number,
                               'status': row['state'], 'project_digest': inputs['project_digest'],
                               'candidate_readiness': readiness, 'inspect': inspect, 'action': action,
                               **({'review_verdict': 'clarify'} if row['state'] == 'reviewed'
                                  and row['review_verdict'] == 'clarify' else {}),
                               'call_limit': row['call_limit'],
                               'dispatch_budget': budget,
                               'usage': self.revision_cycle(number, db=db)['usage']})
            return result

    def candidate_readiness(self, number, *, db=None, inputs=None):
        """外部输入和所需场景绑定须在首次候选前冻结。"""
        from contextlib import nullcontext
        from ..workflows.weekly.validation_plan import compile_validation_plan

        with (self.store.session() if db is None else nullcontext(db)) as db:
            if inputs is None:
                _, inputs, _ = self._baseline(db, number)
            conditions = inputs.get('replay_conditions')
            if conditions is None:
                return {'state': 'legacy', 'reason': None}
            scope = conditions['tool_scope']
            if conditions.get('model_skill_catalog'):
                if set(scope['capabilities']) - {'document.read'}:
                    return {'state': 'blocked', 'reason': 'replay_model_skill_tool_scope',
                            'notice': '模型按需加载的回放工具范围限于 Skill 调用和只读文件。'}
                if (not conditions.get('model_skill_user_turns')
                        and any(message['role'] == 'tool' for message in conditions['context'])):
                    notice = {
                        'permission_revoked': '冻结回放条件时原任务授权已撤回。请从获得稳定授权的新任务收集对照证据。',
                        'permission_history': '冻结记录无法证明同一授权覆盖所有原始轮次。请核对原任务权限与轮次记录。',
                        'context_changed': '原始轮次存在上下文压缩或截断续写，无法重建两个分支的同条件对照。',
                    }.get(conditions.get('model_skill_history_blocker'),
                          '多轮对照缺少可核验的原始轮次或稳定授权，冻结的历史保留供诊断。')
                    return {'state': 'blocked', 'reason': 'replay_model_skill_history', 'notice': notice}
            if scope.get('skill_scripts', False) or 'shell.command' in scope['capabilities']:
                plan = inputs['validation_plan']
                context = conditions['context']
                evidence = conditions.get('script_evidence', {})
                if (scope.get('skill_scripts', False) and set(scope['capabilities']) == {'document.read', 'shell.command'}
                        and not conditions.get('model_skill_catalog') and conditions['model_selection'] is not None
                        and conditions['limits'].get('model_call_limit', 0) != 0
                        and context and context[-1]['role'] == 'user'
                        and all(message['role'] == 'system' for message in context[:-1])
                        and sum(message['kind'] in {'skill', 'skill_invocation'} for message in context) == 1
                        and self._original_invocation_path(conditions) is None
                        and evidence.get('start_tool_record_id') is not None
                        and (plan is None or len(compile_validation_plan(plan['validation_cases'])) == 1)
                        and any(call['tool_record_id'] == evidence['start_tool_record_id']
                                and call.get('inputs_digest') and call.get('environment_digest')
                                and call.get('workspace_digest') for call in evidence['calls'])):
                    return {'state': 'pending_verification', 'reason': None, 'script_replay': True,
                            'notice': '候选派发前核验原脚本运行环境、输入、工作区及读取证据。'}
                return {'state': 'blocked', 'reason': 'replay_script_environment_unavailable',
                        'notice': '缺少单轮脚本回放所需的原任务条件或冻结证据。可用 --plan-only 梳理方案。'}
            resource_root = Path(self.store.path).resolve().parent / 'skill-resources' / inputs['parent_digest']
            invocation_path = self._original_invocation_path(conditions)
            if invocation_path is not None and any(item['role'] == 'tool' for item in conditions['context']):
                return {'state': 'blocked', 'reason': 'replay_deferred_tool_history',
                        'notice': '原上下文含工具结果，可能向对照分支带入旧 Skill 正文。'}
            dynamic = bool(conditions.get('model_skill_catalog'))
            if dynamic:
                external = self._dynamic_external_reads(conditions, resource_root.parent)
            else:
                external = bool(scope['read_roots']) or any(
                    path != invocation_path and not Path(path).resolve().is_relative_to(resource_root)
                    for path in scope['read_files'] or ())
            plan = inputs['validation_plan']
            needs_bindings = plan is not None and len(compile_validation_plan(plan['validation_cases'])) > 1
            if self.frozen_holdouts(db, number) and not self._replay_cases(db, number):
                locked = db.execute('SELECT 1 FROM skill_package_replay_materials WHERE candidate=?', (number,)).fetchone()
                started = db.execute("SELECT 1 FROM skill_package_candidate_calls WHERE candidate=? AND stage='candidate'",
                                     (number,)).fetchone()
                if locked or started:
                    return {'state': 'blocked', 'reason': 'replay_adjacent_missing',
                            'notice': '这轮已无法补交相近任务，不能继续正式盲评。请保留当前记录，下轮在生成新方法前准备相近任务。'}
                return {'state': 'awaiting_materials', 'reason': 'replay_materials_required',
                        'notice': '独立材料已锁定。请在验证计划确定后、生成新方法前，随对照材料一起提交至少一份相近任务。'}
            optional = not external and invocation_path is None
            if optional and not dynamic:
                return {'state': 'not_required', 'reason': None}
            materials = db.execute('SELECT 1 FROM skill_package_replay_materials WHERE candidate=?', (number,)).fetchone()
            if materials is None:
                if optional and not needs_bindings:
                    return {'state': 'not_required', 'reason': None}
                attempted = db.execute("SELECT 1 FROM skill_package_candidate_calls WHERE candidate=? AND stage='candidate'", (number,)).fetchone()
                return {'state': 'blocked' if attempted else 'awaiting_materials',
                        'reason': 'replay_materials_missing_after_candidate' if attempted else 'replay_materials_required',
                        'notice': ('已有候选派发但没有事前材料快照；保留原记录，不能事后补造材料或直接继续。' if attempted else
                                   f'请先用 run-installed-skill-revision {number} --allow-model-revision --call-limit 原基础额度 --plan-only '
                                   '生成验证计划，再冻结原授权材料及所需场景绑定；已有执行须沿用原额度。'
                                   if inputs['validation_plan'] is None else
                                   '请用 freeze-skill-revision-materials 冻结原授权材料及所需场景绑定，再按原编号、原额度运行。')}
            if needs_bindings and self.scenario_bindings(number, db=db) is None:
                return {'state': 'blocked', 'reason': 'replay_scenario_bindings_required',
                        'notice': '既有材料快照缺少完整场景绑定，须按原契约变更与重验流程处理，不能直接生成候选。'}
            return {'state': 'ready', 'reason': None}

    @staticmethod
    def _dynamic_external_reads(conditions, resources):
        scope = conditions['tool_scope']
        roots = [resources / entry['digest'] for _, entry in conditions['model_skill_catalog']]
        return any(not any(Path(path).is_relative_to(root) for root in roots)
                   for path in [*scope['read_roots'], *(scope['read_files'] or ())])

    def package_only_replay(self, inputs):
        """原任务只允许访问本包资源的纯文本回放，无外部材料。"""
        conditions = self._frozen_replay_conditions(inputs)
        scope = conditions['tool_scope']
        resources = Path(self.store.path).resolve().parent / 'skill-resources' / inputs['parent_digest']
        return (set(scope['capabilities']) == {'document.read'} and not scope.get('skill_scripts')
                and not conditions.get('model_skill_catalog') and not scope.get('read_roots')
                and scope.get('read_files') is not None and self._original_invocation_path(conditions) is None
                and all(Path(path).resolve().is_relative_to(resources) for path in scope['read_files'])
                and not any(message['role'] == 'tool' for message in conditions['context']))

    def _original_invocation_path(self, conditions):
        for message in conditions['context']:
            if message.get('navigation') == 'invocation-v1':
                return str(Path(self.store.path).resolve().parent / 'skill-invocations' / (message['digest'] + '.md'))
        return None

    @staticmethod
    def require_isolated_delivery(case):
        if len(case.output_files) != 1 or case.output_files[0] in case.read_files:
            raise StateConflict('文件对照须冻结一个与输入分离的新建交付路径')
        paths = [*case.read_files, *case.output_files]
        if any(PurePosixPath(path).parts[:1] == ('.skill',) for path in paths):
            raise StateConflict('文件对照业务路径不能与 Skill 资源目录重叠')
        try:
            read_replay_manifest(dict.fromkeys(paths, ''))
        except ValueError as error:
            raise StateConflict(str(error)) from error

    def freeze_replay_materials(self, number, sources, *, adjacent_cases=(), scenario_bindings=None):
        """按调用方显式指定的路径与摘要捕获文本；不得把当前文件冒充历史版本。"""
        try:
            read_replay_manifest(dict.fromkeys(sources, ''))
        except ValueError as error:
            raise StateConflict(str(error)) from error
        if len(sources) > 8:
            raise StateConflict('对照材料须明确指定 1 至 8 个文件')
        if len(adjacent_cases) >= PACKAGE_COMPARISON_MAX_CASES:
            raise StateConflict('相近问题最多三个')
        try:
            cases = [PackageReplayCase.model_validate(case).model_dump() for case in adjacent_cases]
        except ValidationError as error:
            raise StateConflict('相近回归案例须包含合法的名称、正文及回放材料') from error
        serialized_cases = json.dumps(cases, ensure_ascii=False, sort_keys=True)
        request = json.dumps(sources, ensure_ascii=False, sort_keys=True)
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row, inputs, _ = self._baseline(db, number)
            saved = db.execute('SELECT request,digest FROM skill_package_replay_materials WHERE candidate=?', (number,)).fetchone()
            if saved:
                if (saved['request'] != request or self._replay_cases(db, number) != cases
                        or self.scenario_bindings(number, db=db) != scenario_bindings):
                    raise StateConflict('对照材料已经冻结，不能覆盖或挑换文件')
                return {'digest': saved['digest'], 'files': sorted(sources)} | ({'adjacent_cases': [case['name'] for case in cases]} if cases else {})
            if row['candidate_digest'] is not None or db.execute(
                    "SELECT 1 FROM skill_package_candidate_calls WHERE candidate=? AND stage='candidate'", (number,)).fetchone():
                raise StateConflict('须在首次候选生成前冻结对照材料，不能看到候选后再挑材料')
            if inputs['validation_plan'] is None:
                raise StateConflict('请先冻结验收计划，再提交对照材料与场景绑定；可用 run-installed-skill-revision --plan-only 完成规划')
            conditions = inputs.get('replay_conditions')
            if conditions is None:
                raise StateConflict('旧修订没有冻结复跑条件，不能补造材料来源')
            expected = sha256(json.dumps(conditions, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            if expected != inputs['replay_conditions_digest']:
                raise StateConflict('冻结对照条件摘要不匹配')
            writing = set(conditions['tool_scope']['capabilities']) == {'document.read', 'artifact.write'}
            explicit = frozen_skill_invocation(conditions['context']) is not None
            for case in map(PackageReplayCase.model_validate, cases):
                if explicit != (case.skill_arguments is not None):
                    raise StateConflict('相近回归须匹配原任务的显式 Skill 调用方式和参数')
                if case.shell or case.mcp_tools or case.followups or (not writing and (case.output_files or case.read_files)):
                    raise StateConflict('相近回归的工具与材料须匹配原任务回放范围')
                if writing:
                    self.require_isolated_delivery(case)
            names = {'原任务对照'}
            packets = {comparable_packet(conditions['goal']).strip()}
            context = conditions.get('context', [])
            if context and context[-1].get('content'):
                packets.add(comparable_packet(context[-1]['content']).strip())
            packets.update(comparable_packet(context[index]['content']).strip()
                           for index in conditions.get('model_skill_user_turns', ()))
            for case in cases:
                normalized = comparable_packet(case['packet']).strip()
                name = case['name'].strip()
                if not name or name in names or normalized in packets:
                    raise StateConflict('相近问题须有不同的名称和正文，不能重复原问题或其他案例')
                names.add(name)
                packets.add(normalized)
            from ..workflows.weekly.validation_plan import compile_validation_plan
            plan = inputs['validation_plan']
            if plan is not None and len(compile_validation_plan(plan['validation_cases'])) > 1 and scenario_bindings is None:
                raise StateConflict('多场景验证计划须与材料同时冻结完整场景绑定，不能只保存材料后再补映射')
            if scenario_bindings is not None:
                if inputs['validation_plan'] is None:
                    raise StateConflict('须先冻结验证计划，再绑定场景')
                scenarios = compile_validation_plan(inputs['validation_plan']['validation_cases'])
                if (not isinstance(scenario_bindings, dict)
                        or any(not isinstance(value, str) for value in scenario_bindings.values())
                        or set(scenario_bindings) != {'原任务对照', *(case['name'] for case in cases)}
                        or set(scenario_bindings.values()) != {scenario['name'] for scenario in scenarios}):
                    raise StateConflict('场景绑定须覆盖全部对照任务和验证场景，名称须与冻结计划一致')
                serialized_bindings = json.dumps(scenario_bindings, ensure_ascii=False, sort_keys=True)
                plan_digest = sha256(json.dumps(inputs['validation_plan'], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
                db.execute('INSERT INTO skill_package_scenario_bindings VALUES (?,?,?,?)',
                           (number, serialized_bindings, sha256(serialized_bindings.encode()).hexdigest(), plan_digest))
            scope = conditions['tool_scope']
            dynamic = bool(conditions.get('model_skill_catalog'))
            if 'document.read' not in scope['capabilities'] and (sources or not dynamic):
                raise StateConflict('原任务未授予文件读取能力')
            resources = Path(self.store.path).resolve().parent / 'skill-resources'
            files = {}
            invocation_path = self._original_invocation_path(conditions)
            if not sources:
                reads = scope['read_files']
                empty_allowed = (not self._dynamic_external_reads(conditions, resources) if dynamic else
                                 invocation_path is not None and reads is not None and not scope['read_roots']
                                 and all(path == invocation_path or Path(path).is_relative_to(resources / inputs['parent_digest'])
                                         for path in reads))
                if not empty_allowed and not (cases and self.package_only_replay(inputs)):
                    raise StateConflict('对照材料须明确指定 1 至 8 个文件')
            for name, source in sources.items():
                path = Path(source['path'])
                resolved = path.resolve()
                if dynamic and resolved.is_relative_to(resources):
                    raise StateConflict('冻结包的 Skill 资源不能作为外部业务材料')
                if invocation_path is not None and (str(resolved) == invocation_path or name == REPLAY_INVOCATION_FILE
                        or name.startswith(REPLAY_INVOCATION_FILE + '/')):
                    raise StateConflict('Skill 调用正文的隔离路径不能作为业务材料冻结')
                if (not path.is_absolute() or path.name == '.env' or path.name.startswith('.env.')
                        or not (str(resolved) in (scope['read_files'] or ())
                                or any(resolved.is_relative_to(root) for root in scope['read_roots']))):
                    raise StateConflict('材料路径不在冻结的普通文件读取范围内')
                content, error = capture_verified_file({'path': str(path), 'after_sha256': source['sha256']})
                if error:
                    raise StateConflict('无法冻结指定材料：' + error)
                files[name] = content.decode('utf-8')
            try:
                RuntimeCase(name='冻结对照材料', packet=conditions['goal'], read_files=files)
            except ValidationError as error:
                raise StateConflict('对照材料超过现有 Runtime 回放限制，不截断原文') from error
            if frozen := self.frozen_holdouts(db, number):
                if not cases:
                    raise StateConflict('正式盲评还需要至少一份相近任务。请随对照材料一起提交，本次没有锁定对照材料。')
                check_package_holdout_overlap(inputs,
                    [PackageReplayCase.model_validate(case) for case in frozen['manifest']['cases']],
                    [PackageReplayCase.model_validate(case) for case in cases], files)
            manifest = read_replay_manifest(files)
            digest = sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
            db.execute('INSERT INTO skill_package_replay_materials(candidate,request,files,digest) VALUES (?,?,?,?)',
                       (number, request, json.dumps(files, ensure_ascii=False), digest))
            db.execute('INSERT INTO skill_package_replay_cases VALUES (?,?,?)',
                       (number, serialized_cases, sha256(serialized_cases.encode()).hexdigest()))
            return {'digest': digest, 'files': sorted(files)} | ({'adjacent_cases': [case['name'] for case in cases]} if cases else {})

    def scenario_bindings(self, number, *, db=None):
        from contextlib import nullcontext
        with (self.store.session() if db is None else nullcontext(db)) as db:
            row = db.execute('SELECT * FROM skill_package_scenario_bindings WHERE candidate=?', (number,)).fetchone()
            if row is None:
                return None
            inputs = json.loads(db.execute('SELECT inputs FROM skill_package_candidates WHERE id=?', (number,)).fetchone()['inputs'])
            plan_digest = sha256(json.dumps(inputs['validation_plan'], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            if sha256(row['bindings'].encode()).hexdigest() != row['digest'] or plan_digest != row['plan_digest']:
                raise StateConflict('冻结场景绑定或验证计划摘要不匹配')
            return json.loads(row['bindings'])

    @staticmethod
    def _replay_cases(db, number):
        row = db.execute('SELECT cases,digest FROM skill_package_replay_cases WHERE candidate=?', (number,)).fetchone()
        if row is None:
            return []
        if sha256(row['cases'].encode()).hexdigest() != row['digest']:
            raise StateConflict('冻结相近问题摘要不匹配')
        return json.loads(row['cases'])

    def replay_cases(self, number):
        with self.store.session() as db:
            self._baseline(db, number)
            return self._replay_cases(db, number)

    def earlier_revision_materials(self, db, cycle, number):
        # 同一轮追加反馈后，旧稿、原始快照及回归题仍属于改进材料。未使用的盲评题不自动继承。
        for member in cycle['members']:
            if member == number:
                continue
            row = db.execute('SELECT inputs FROM skill_package_candidates WHERE id=?', (member,)).fetchone()
            inputs = json.loads(row['inputs'])
            yield inputs['feedback']
            yield inputs['origin']['content']
            if inputs.get('replay_conditions'):
                conditions = self._frozen_replay_conditions(inputs)
                yield conditions['goal']
                if invocation := frozen_skill_invocation(conditions['context']):
                    yield invocation['arguments']
            yield from (self._replay_materials(db, member) or {}).values()
            for data in self._replay_cases(db, member):
                case = PackageReplayCase.model_validate(data)
                yield case.packet
                yield from case.material_turns()
                yield from case.read_files.values()

    @staticmethod
    def holdout_window_closed(db, row, cycle):
        return row['candidate_digest'] is not None or db.execute("""
            SELECT 1 FROM skill_package_revision_lineage l
            JOIN skill_package_candidate_calls c ON c.candidate=l.candidate
            WHERE l.root=? LIMIT 1""", (cycle['root'],)).fetchone() is not None

    @staticmethod
    def frozen_holdouts(db, number):
        row = db.execute('SELECT manifest,digest FROM skill_package_holdouts WHERE candidate=?', (number,)).fetchone()
        if row is None:
            return None
        manifest = json.loads(row['manifest'])
        digest = sha256(json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        if digest != row['digest']:
            raise StateConflict('冻结盲评清单摘要不匹配')
        return {'digest': row['digest'], 'manifest': manifest}

    @staticmethod
    def _replay_materials(db, number):
        row = db.execute('SELECT files,digest FROM skill_package_replay_materials WHERE candidate=?', (number,)).fetchone()
        if row is None:
            return None
        files = json.loads(row['files'])
        digest = sha256(json.dumps(read_replay_manifest(files), sort_keys=True).encode()).hexdigest()
        if digest != row['digest']:
            raise StateConflict('冻结材料摘要不匹配')
        return files

    def replay_materials(self, number):
        with self.store.session() as db:
            self._baseline(db, number)
            files = self._replay_materials(db, number)
            if files is None:
                raise StateConflict('尚未冻结对照材料')
            return files

    def for_task(self, task_id):
        with self.store.session() as db:
            numbers = [row['id'] for row in db.execute('''SELECT id FROM skill_package_candidates
                WHERE json_extract(inputs,'$.origin.task_id')=? ORDER BY id DESC''', (task_id,))]
        return [self.status(number) for number in numbers]

    def _generation_digest(self, db, number, control):
        if (not control or (control['state'], control['authorized']) not in (('planned', 1), ('revoked', 0))
                or not control['plan_only'] or control['error']):
            return None
        row = db.execute('SELECT inputs,candidate_digest FROM skill_package_candidates WHERE id=?', (number,)).fetchone()
        inputs = json.loads(row['inputs'])
        budget = self.revision_budget(number, db=db)
        if (not inputs.get('validation_plan') or row['candidate_digest'] or budget['used'] >= budget['total_limit']
                or db.execute("SELECT 1 FROM skill_package_candidate_calls WHERE candidate=? AND stage='candidate'", (number,)).fetchone()
                or self.candidate_readiness(number, db=db, inputs=inputs)['reason']):
            return None
        material = db.execute('SELECT digest FROM skill_package_replay_materials WHERE candidate=?', (number,)).fetchone()
        frozen = self.frozen_holdouts(db, number)
        snapshot = ['generate', number, control['epoch'], control['context_budget'], budget, inputs,
                    material[0] if material else None, self._replay_cases(db, number),
                    self.scenario_bindings(number, db=db), frozen['digest'] if frozen else None]
        return sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()

    def _resume_digest(self, db, number, control):
        if (not control or control['state'] != 'waiting' or control['authorized']
                or control['error'] != 'service_interrupted'):
            return None
        budget = self.revision_budget(number, db=db)
        if budget['used'] >= budget['total_limit']:
            return None
        calls = db.execute('''SELECT stage,attempt,request_digest,response FROM skill_package_candidate_calls
            WHERE candidate=? ORDER BY rowid''', (number,)).fetchall()
        if any(call['response'] is None for call in calls):
            return None
        row = db.execute('SELECT parent,inputs,candidate_digest FROM skill_package_candidates WHERE id=?',
                         (number,)).fetchone()
        if db.execute('SELECT 1 FROM skill_package_releases WHERE candidate=?', (number,)).fetchone():
            return None
        if not control['plan_only'] and self.candidate_readiness(number, db=db, inputs=json.loads(row['inputs']))['state'] == 'blocked':
            return None
        snapshot = [number, control['epoch'], control['plan_only'], budget, tuple(row), [tuple(c) for c in calls]]
        return sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()

    def authorize_execution(self, number, selection, call_limit, *, plan_only=False, first_run_only=False, resume_digest=None):
        serialized = json.dumps(selection, ensure_ascii=False, sort_keys=True)
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            _, inputs, _ = self._baseline(db, number)
            cycle = self.revision_cycle(number, db=db)
            previous_controls = db.execute('''SELECT r.model_selection,r.call_limit FROM skill_package_revision_controls r
                JOIN skill_package_revision_lineage l ON l.candidate=r.candidate WHERE l.root=?''', (cycle['root'],))
            if any((row['model_selection'], row['call_limit']) != (serialized, call_limit) for row in previous_controls):
                raise StateConflict('同一修订周期的模型与总额度已冻结，追加反馈不能重置')
            row = db.execute('SELECT * FROM skill_package_revision_controls WHERE candidate=?', (number,)).fetchone()
            if resume_digest is not None:
                expected = None
                if row and not first_run_only:
                    if row['state'] in ('planned', 'revoked') and not plan_only:
                        expected = self._generation_digest(db, number, row)
                    elif bool(row['plan_only']) == plan_only:
                        expected = self._resume_digest(db, number, row)
                if expected != resume_digest:
                    raise StateConflict('这次修订的进度、授权或额度已变化，请重新查看后再决定。')
            if row is not None:
                if first_run_only:
                    raise StateConflict('这项建议已处理或已暂停，本次没有重新启动。请重新查看进度。')
                if (row['model_selection'], row['call_limit']) != (serialized, call_limit):
                    raise StateConflict('原修订的模型与额度已冻结，不能重建或重置')
                if row['error'] in (REPEATED_CANDIDATE, REPEATED_REGRESSION):
                    raise StateConflict(row['error'])
                if row['state'] in ('queued', 'running') and bool(row['plan_only']) != plan_only:
                    raise StateConflict('当前修订已排队或执行，不能中途切换仅规划模式')
                if row['state'] == 'planned' and plan_only:
                    return
                if row['state'] in ('queued', 'running', 'reviewed', 'no_change_required'):
                    return
                if (row['state'] in ('waiting', 'revoked') and row['error'] == 'dispatch_budget_exhausted'
                        and not (plan_only and inputs['validation_plan'] is not None)):
                    budget = self.revision_budget(number, db=db)
                    if budget['used'] >= budget['total_limit']:
                        raise StateConflict('修订派发额度已耗尽，请先登记追加额度，再提交执行')
                db.execute("""UPDATE skill_package_revision_controls SET state='queued',authorized=1,
                    epoch=epoch+1,error=NULL,plan_only=? WHERE candidate=?""", (int(plan_only), number))
            else:
                db.execute("""INSERT INTO skill_package_revision_controls
                    (candidate,state,authorized,epoch,model_selection,call_limit,plan_only)
                    VALUES (?,'queued',1,1,?,?,?)""", (number, serialized, call_limit, int(plan_only)))

    def claim_execution(self):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT * FROM skill_package_revision_controls WHERE state='queued' AND authorized ORDER BY candidate LIMIT 1").fetchone()
            if row is None:
                return None
            db.execute("UPDATE skill_package_revision_controls SET state='running',error=NULL WHERE candidate=?", (row['candidate'],))
            return dict(row) | {'state': 'running', 'model_selection': json.loads(row['model_selection'])}

    @staticmethod
    def require_execution(db, job):
        row = db.execute('SELECT state,authorized,epoch FROM skill_package_revision_controls WHERE candidate=?', (job['candidate'],)).fetchone()
        if row is None or not row['authorized'] or row['epoch'] != job['epoch'] or row['state'] != 'running':
            raise StateConflict('本轮包修订执行授权已变化')

    def freeze_budget(self, job, budget):
        value = json.dumps([budget.context_window, budget.output_reserve, budget.thinking_level] if budget else None)
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            self.require_execution(db, job)
            root = self.revision_cycle(job['candidate'], db=db)['root']
            previous_budgets = db.execute('''SELECT r.context_budget FROM skill_package_revision_controls r
                JOIN skill_package_revision_lineage l ON l.candidate=r.candidate
                WHERE l.root=? AND r.context_budget IS NOT NULL''', (root,))
            if any(row['context_budget'] != value for row in previous_budgets):
                raise StateConflict('同一修订周期的上下文预算或思考配置已冻结，不能借反馈更换')
            row = db.execute('SELECT context_budget FROM skill_package_revision_controls WHERE candidate=?', (job['candidate'],)).fetchone()
            if row['context_budget'] is not None and row['context_budget'] != value:
                raise StateConflict('冻结的上下文预算或推理级别已变化')
            db.execute('UPDATE skill_package_revision_controls SET context_budget=? WHERE candidate=?', (value, job['candidate']))

    def finish_execution(self, job, state, error=None):
        with self.store.session() as db:
            if error == 'service_interrupted':
                db.execute("""UPDATE skill_package_revision_controls SET state=?,authorized=0,epoch=epoch+1,error=?
                    WHERE candidate=? AND epoch=? AND state='running'""", (state, error, job['candidate'], job['epoch']))
            else:
                db.execute("""UPDATE skill_package_revision_controls SET state=?,error=?
                    WHERE candidate=? AND epoch=? AND state='running'""", (state, error, job['candidate'], job['epoch']))

    def revoke_execution(self, number, *, expected_epoch=None):
        with self.store.session() as db:
            if expected_epoch is not None:
                db.execute('BEGIN IMMEDIATE')
                current = db.execute("""SELECT 1 FROM skill_package_revision_controls r
                    WHERE candidate=? AND authorized=1 AND epoch=? AND state IN ('running','queued','reviewed','planned','waiting')
                    AND NOT EXISTS (SELECT 1 FROM skill_package_releases p WHERE p.candidate=r.candidate)""",
                    (number, expected_epoch)).fetchone()
                if current is None:
                    raise StateConflict('这次修订的状态已变化，请重新查看进度。')
            db.execute("""UPDATE skill_package_revision_controls SET authorized=0,epoch=epoch+1,state='revoked'
                WHERE candidate=?""", (number,))

    def recover_executions(self):
        with self.store.session() as db:
            db.execute("""UPDATE skill_package_revision_controls SET state='waiting',authorized=0,
                epoch=epoch+1,error='service_interrupted'
                WHERE state='running' OR (state='waiting' AND authorized=1 AND error='service_interrupted')""")

    def _check_preferences(self, task, inputs):
        if task is None:
            raise StateConflict('找不到原任务，无法核对项目偏好。请用新任务提出改进。')
        ids = json.loads(task['preference_ids'])
        if not ids and not task['memory_chars_used']:
            return
        if (not ids or task['project_digest'] != inputs['project_digest']
                or not self.preferences_authorized or not self.preferences_authorized(
                    dict(task), inputs['model_selection'], replay_context=inputs['replay_conditions']['context'])):
            raise StateConflict('原任务用过的项目偏好已变化或无法共享。请用当前设置完成一次新任务，再提出改进。')

    def _baseline(self, db, number, *, confirming_checks=False):
        row = db.execute('SELECT * FROM skill_package_candidates WHERE id=?', (number,)).fetchone()
        if row is None:
            raise KeyError(number)
        lineage = db.execute('SELECT root,superseded_by FROM skill_package_revision_lineage WHERE candidate=?', (number,)).fetchone()
        if lineage['superseded_by'] is not None:
            raise StateConflict('同一项目 Skill 已有更新反馈，旧候选已归档，不能继续生成或发布')
        inputs = json.loads(row['inputs'])
        if invalid_practices(db, lineage['root'], inputs['project_digest']).difference(inputs.get('excluded_practices', ())):
            raise StateConflict(PRACTICE_NOTICE)
        task = db.execute('''SELECT preference_ids,memory_chars_used,project_digest,observation_scope,
                             project_preference_source,skill_scope FROM runtime_tasks WHERE id=?''',
                          (inputs['origin']['task_id'],)).fetchone()
        self._check_preferences(task, inputs)
        require_personal(db, row['parent'])
        item = self.library._detail(db, row['parent'])
        if item['removed_at'] is not None or item['status'] == 'rejected':
            raise StateConflict('候选基线已不可用')
        package = self.library._snapshot(db, row['parent'], inputs['parent_digest'])
        if item['acceptance_rules'] is None or item['acceptance_rules']['digest'] != inputs['rules_digest']:
            raise StateConflict('冻结验收规则已变化')
        self.library.check_rule_source(db, row['parent'])
        binding = db.execute('SELECT version FROM installed_skill_bindings WHERE project_digest=? AND skill_id=?',
                             (inputs['project_digest'], item['skill_id'])).fetchone()
        expected = inputs['bound_version']
        if confirming_checks:
            release = db.execute('SELECT version FROM skill_package_releases WHERE candidate=? AND project_digest=?',
                                 (number, inputs['project_digest'])).fetchone()
            if release:
                self.library.require_trial_rules(db, release['version'], row['parent'])
                expected = release['version']
        if (binding['version'] if binding else None) != expected:
            raise StateConflict('项目绑定已变化，旧候选不能继续处理')
        return row, inputs, package

    def baseline(self, number):
        with self.store.session() as db:
            db.execute('BEGIN')
            row, inputs, package = self._baseline(db, number)
            return {'id': number, 'parent': row['parent'], 'inputs': inputs, 'package': package}

    def save(self, number, raw, *, authorize=None, attempt=1):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            if authorize is not None:
                authorize(db)
            row, inputs, package = self._baseline(db, number)
            if inputs['validation_plan'] is None:
                raise StateConflict('必须先冻结验收计划，再生成候选')
            candidate = apply_package_patch(package, raw, editable_paths=inputs['editable_paths'])
            if row['candidate_digest'] is not None:
                if row['candidate_digest'] != candidate.digest:
                    raise StateConflict('候选已保存，不能覆盖原候选及其审查对象')
                return candidate.digest
            if db.execute('SELECT 1 FROM skill_package_candidate_history WHERE candidate=? AND digest=?',
                          (number, candidate.digest)).fetchone():
                raise StateConflict(REPEATED_CANDIDATE)
            db.executemany('INSERT INTO skill_package_candidate_files VALUES (?,?,?,?)',
                           [(number, item.path, item.content, item.digest) for item in candidate.files])
            db.execute('UPDATE skill_package_candidates SET candidate_digest=?,candidate_attempt=? WHERE id=?', (candidate.digest, attempt, number))
            return candidate.digest

    def prepare_trial_version(self, number):
        """登记固定候选供正式 Runtime 试用，不确认质量、不绑定或发布。"""
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row, inputs, _ = self._baseline(db, number)
            package = self._candidate(db, number)
            review = db.execute('SELECT * FROM skill_package_candidate_reviews WHERE candidate=?', (number,)).fetchone()
            plan_digest = sha256(json.dumps(inputs['validation_plan'], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            if (review is None or json.loads(review['review'])['verdict'] != 'pass'
                    or (review['digest'], review['rules_digest'], review['plan_digest']) !=
                    (package.digest, inputs['rules_digest'], plan_digest)):
                raise StateConflict('完整候选须先通过对应冻结规则与计划的独立审查')
            previous = db.execute('SELECT version FROM skill_package_trial_versions WHERE candidate=? AND digest=?',
                                  (number, package.digest)).fetchone()
            if previous:
                self.library._snapshot(db, previous['version'], package.digest)
                self.library.require_trial_rules(db, previous['version'], row['parent'])
                return self.library._detail(db, previous['version'])
            parent = self.library._detail(db, row['parent'])
            if db.execute('SELECT 1 FROM skill_installations WHERE skill_id=? AND digest=?',
                          (parent['skill_id'], package.digest)).fetchone():
                raise StateConflict('同一身份下已有相同内容版本，请先核对来源，不能冒充本次 RSI 试用版本')
            version = 'installed-' + uuid4().hex
            source = {'kind': 'rsi_candidate', 'revision': number, 'parent': row['parent'],
                      'content_sha256': package.digest, 'rules_digest': inputs['rules_digest'],
                      'project_digest': inputs['project_digest'],
                      'plan_digest': plan_digest, 'license': parent['source'].get('license')}
            # 评测仍按同一套冻结标准。将已确认要求和待确认建议分别随新版留存。
            source['project_checks'] = inputs['replay_conditions'].get('project_checks', [])
            source['suggested_checks'] = self._rule_proposal(db, row, inputs).get('suggested_checks', [])
            original = db.execute('SELECT * FROM skill_versions WHERE id=?', (row['parent'],)).fetchone()
            self.library._prepare_runtime_resources(package)
            db.execute("""INSERT INTO skill_versions(id,markdown,parent,metadata,dependencies,evidence)
                VALUES (?,?,?,?,?,?)""", (version, '', row['parent'], original['metadata'],
                    original['dependencies'], json.dumps({'package_revision': number, 'trial_only': True})))
            inherit_personal(db, version, row['parent'])
            db.execute('''INSERT INTO skill_installations(version,skill_id,digest,source,status,listing_fallback)
                          VALUES (?,?,?,?,?,?)''',
                       (version, parent['skill_id'], package.digest, json.dumps(source, ensure_ascii=False), 'pending',
                        _first_skill_line(package.document.markdown)))
            db.execute('INSERT INTO skill_install_sources(version,source) VALUES (?,?)', (version, json.dumps(source, ensure_ascii=False)))
            db.execute("""INSERT INTO skill_acceptance_rules(version,source_path,content,digest)
                SELECT ?,source_path,content,digest FROM skill_acceptance_rules WHERE version=?""", (version, row['parent']))
            self.library.require_trial_rules(db, version, row['parent'])
            db.execute('INSERT INTO skill_package_trial_versions VALUES (?,?,?)', (number, package.digest, version))
            return self.library._detail(db, version)

    def repair_history(self, number):
        with self.store.session() as db:
            history = [{'attempt': row['attempt'], 'candidate_digest': row['digest'],
                        'review': json.loads(row['review']), 'candidate_diff': row['diff']}
                       for row in db.execute('SELECT * FROM skill_package_candidate_history WHERE candidate=? ORDER BY attempt', (number,))]
            failures = {row['attempt']: json.loads(row['evidence']) for row in db.execute(
                'SELECT attempt,evidence FROM skill_package_sample_repairs WHERE candidate=?', (number,))}
            inputs = json.loads(db.execute('SELECT inputs FROM skill_package_candidates WHERE id=?',
                                           (number,)).fetchone()[0]) if history else {}
            alternatives = {row['attempt']: {'objective': row['objective'], 'metrics': json.loads(row['metrics'])}
                for row in db.execute('SELECT attempt,objective,metrics FROM skill_package_alternatives WHERE candidate=?', (number,))}
            for item in history:
                if item['attempt'] in alternatives:
                    item['alternative'] = alternatives[item['attempt']]
                if inputs.get('revision_guidance_version', 0) >= 6:
                    archived = {'id': number, 'candidate_attempt': item['attempt'],
                                'candidate_digest': item['candidate_digest']}
                    note = saved_reflection(db, archived, inputs).get('reflection')
                    if note:
                        item['prior_hypothesis'] = {key: note[key] for key in ('hypothesis', 'change', 'risk')}
                if item['attempt'] in failures:
                    item['sample_failure'] = failures[item['attempt']]
            history.extend({'attempt': row['attempt'], 'no_change': 'covered_by_baseline',
                            'review': json.loads(row['review'])}
                           for row in db.execute("""SELECT * FROM skill_package_coverage_reviews
                               WHERE candidate=? AND json_extract(review,'$.verdict')='revise'""", (number,)))
            return sorted(history, key=lambda item: item['attempt'])

    def retire_rejected_candidate(self, number, *, authorize):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            authorize(db)
            self._archive_candidate(db, number, verdict='revise')

    def _archive_candidate(self, db, number, *, verdict):
        """调用方在同一事务核实退回依据；原一致性审查保持原样。"""
        row, inputs, baseline = self._baseline(db, number)
        candidate = self._candidate(db, number)
        review = db.execute('SELECT * FROM skill_package_candidate_reviews WHERE candidate=?', (number,)).fetchone()
        plan_digest = sha256(json.dumps(inputs['validation_plan'], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        if (review is None or json.loads(review['review'])['verdict'] != verdict
                or (review['digest'], review['rules_digest'], review['plan_digest']) !=
                (candidate.digest, inputs['rules_digest'], plan_digest)):
            raise StateConflict('当前完整候选的一致性审查与退回依据不匹配，不能进入修复')
        attempt = row['candidate_attempt']
        if attempt >= SKILL_REPAIR_MAX_ROUNDS:
            raise SkillPatchError('包候选累计三轮已用完，保留最后候选与审查，不再生成')
        originals = {item.path: item.content for item in baseline.files}
        diff = '\n'.join('\n'.join(unified_diff(originals[item.path].decode('utf-8').splitlines(),
            item.content.decode('utf-8').splitlines(), fromfile=item.path, tofile=item.path, lineterm=''))
            for item in candidate.files if item.content != originals[item.path])
        db.execute('INSERT INTO skill_package_candidate_history VALUES (?,?,?,?,?,?,?,?)',
                   (number, attempt, candidate.digest, review['review'], review['model'],
                    review['rules_digest'], review['plan_digest'], diff))
        db.execute("""INSERT INTO skill_package_candidate_history_files
            SELECT candidate,?,path,content,digest FROM skill_package_candidate_files WHERE candidate=?""", (attempt, number))
        db.execute('DELETE FROM skill_package_candidate_files WHERE candidate=?', (number,))
        db.execute('DELETE FROM skill_package_candidate_reviews WHERE candidate=?', (number,))
        db.execute('UPDATE skill_package_candidates SET candidate_digest=NULL WHERE id=?', (number,))

    def candidate(self, number):
        with self.store.session() as db:
            db.execute('BEGIN')
            self._baseline(db, number)
            return self._candidate(db, number)

    @staticmethod
    def _candidate(db, number):
        row = db.execute('SELECT candidate_digest FROM skill_package_candidates WHERE id=?', (number,)).fetchone()
        if row['candidate_digest'] is None:
            raise StateConflict('尚未生成完整包候选')
        files = db.execute('SELECT * FROM skill_package_candidate_files WHERE candidate=? ORDER BY path', (number,)).fetchall()
        if any(sha256(item['content']).hexdigest() != item['digest'] for item in files):
            raise StateConflict('候选文件摘要不匹配')
        package = SkillPackage(tuple(PackageFile(item['path'], item['content']) for item in files))
        if package.digest != row['candidate_digest']:
            raise StateConflict('候选包清单不完整')
        return package
