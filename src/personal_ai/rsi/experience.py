"""按项目从修订与审查记录读取经验，不复制材料，不自动启用旧方案。"""
from hashlib import sha256
import json

from .reflection import saved_reflection
from .versions import version_state


def applicability(row, model_matches):
    reasons = []
    if row['superseded_by']:
        reasons.append('已有更新要求')
    if row['removed_at'] or row['installation'] in (None, 'rejected'):
        reasons.append('原技能不可用')
    if (row['released'] or row['bound']) != row['active']:
        reasons.append('项目使用的技能版本已变化')
    if not row['rules'] or row['rules'] != row['current_rules']:
        reasons.append('原验收规则无法匹配')
    if not row['parent_digest'] or row['parent_digest'] != row['installed_digest']:
        reasons.append('原技能内容记录无法匹配')
    selection = json.loads(row['selection'] or 'null')
    if not isinstance(selection, dict) or not selection.get('alias') or not model_matches:
        reasons.append('缺少可核对的模型配置')
    elif not model_matches(selection):
        reasons.append('原模型配置已变化或不可用')
    if row['script']:
        reasons.append('运行脚本的依赖需另行核对')
    return reasons


def project_experience(store, project_key, *, limit=10, model_matches=None):
    project = sha256(project_key.encode()).hexdigest()
    with store.session() as db:
        db.execute('BEGIN')
        rows = db.execute('''WITH recent AS (
                SELECT c.id FROM skill_package_candidates c
                JOIN skill_package_revision_lineage l ON l.candidate=c.id
                WHERE json_extract(c.inputs,'$.project_digest')=:project AND (c.candidate_digest IS NOT NULL
                    OR EXISTS(SELECT 1 FROM skill_package_candidate_history h WHERE h.candidate=c.id))
                ORDER BY c.id DESC LIMIT :limit
            ), selected AS (
                SELECT id FROM recent UNION
                SELECT p.candidate FROM skill_package_releases p
                JOIN installed_skill_bindings b ON b.project_digest=p.project_digest AND b.version=p.version
                WHERE p.project_digest=:project
            ) SELECT c.id,c.candidate_digest,c.candidate_attempt,
                json_extract(c.inputs,'$.revision_guidance_version') guidance,
                json_extract(c.inputs,'$.origin.task_id') task,
                json_extract(r.review,'$.verdict') verdict, p.created_at published_at,
                json_extract(c.inputs,'$.model_selection') selection,
                json_extract(c.inputs,'$.replay_conditions.tool_scope.skill_scripts') script,
                json_extract(c.inputs,'$.rules_digest') rules, a.digest current_rules,
                json_extract(c.inputs,'$.parent_digest') parent_digest, i.digest installed_digest,
                json_extract(c.inputs,'$.bound_version') bound, p.version released, b.version active,
                i.status installation, k.removed_at, l.superseded_by, e.evaluation, v.status test_status
            FROM skill_package_candidates c
            JOIN skill_package_revision_lineage l ON l.candidate=c.id
            LEFT JOIN skill_installations i ON i.version=c.parent
            LEFT JOIN skill_library k ON k.id=i.skill_id
            LEFT JOIN skill_acceptance_rules a ON a.version=c.parent
            LEFT JOIN installed_skill_bindings b ON b.skill_id=i.skill_id AND b.project_digest=json_extract(c.inputs,'$.project_digest')
            LEFT JOIN skill_package_releases p ON p.candidate=c.id
            LEFT JOIN skill_package_candidate_reviews r ON r.candidate=c.id AND r.digest=c.candidate_digest
            LEFT JOIN skill_package_comparisons e ON e.candidate=c.id AND e.digest=c.candidate_digest
            LEFT JOIN evaluations v ON v.id=e.evaluation
            WHERE c.id IN (SELECT id FROM selected) AND json_extract(c.inputs,'$.project_digest')=:project
            ORDER BY c.id DESC''', {'project': project, 'limit': limit})
        entries = []
        for row in rows:
            number = row['id']
            inputs = {'revision_guidance_version': row['guidance'] or 0}
            previous = []
            for old in db.execute('''SELECT attempt candidate_attempt,digest candidate_digest,candidate id,
                        json_extract(review,'$.verdict') verdict,
                        EXISTS(SELECT 1 FROM skill_package_alternatives a WHERE a.candidate=? AND a.attempt=h.attempt) alternative
                    FROM skill_package_candidate_history h WHERE candidate=? ORDER BY attempt''', (number, number)):
                previous.append({'attempt': old['candidate_attempt'], 'verdict': old['verdict'], 'alternative': bool(old['alternative']),
                                 **saved_reflection(db, old, inputs)})
            entries.append({'revision': number, 'task': row['task'], 'review': row['verdict'],
                            'published_at': row['published_at'], 'superseded': bool(row['superseded_by']),
                            'evaluation': row['evaluation'], 'evaluation_status': row['test_status'],
                            'version': version_state(db, number), 'previous': previous,
                            'recheck': applicability(row, model_matches),
                            **saved_reflection(db, row, inputs)})
        return entries


def revision_targets(store, project_key, action):
    project = sha256(project_key.encode()).hexdigest()
    with store.session() as db:
        return [dict(row) for row in db.execute('''SELECT c.id, s.alias name, i.skill_id, r.epoch,
                json_extract(c.inputs,'$.origin.task_id') task
            FROM skill_package_candidates c JOIN skill_installations i ON i.version=c.parent
            JOIN skill_library s ON s.id=i.skill_id
            JOIN skill_package_revision_lineage l ON l.candidate=c.id
            LEFT JOIN skill_package_revision_controls r ON r.candidate=c.id
            LEFT JOIN skill_package_releases p ON p.candidate=c.id
            LEFT JOIN installed_skill_bindings b ON b.skill_id=i.skill_id AND b.project_digest=:project
            WHERE json_extract(c.inputs,'$.project_digest')=:project AND l.superseded_by IS NULL
                AND ((:action='verify' AND r.candidate IS NULL AND p.candidate IS NULL AND c.candidate_digest IS NULL)
                    OR (:action='stop' AND r.authorized=1 AND p.candidate IS NULL
                      AND r.state IN ('running','queued','reviewed','planned','waiting'))
                    OR (:action='rollback' AND p.version=b.version))
            ORDER BY p.created_at DESC,c.id DESC''', {'project': project, 'action': action})]
