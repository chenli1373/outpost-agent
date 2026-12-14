"""按项目从修订与审查记录读取经验，不复制材料，不自动启用旧方案。"""
from hashlib import sha256

from .reflection import saved_reflection
from .versions import version_state


def project_experience(store, project_key, *, limit=10):
    project = sha256(project_key.encode()).hexdigest()
    with store.session() as db:
        db.execute('BEGIN')
        rows = db.execute('''SELECT c.id,c.candidate_digest,c.candidate_attempt,
                json_extract(c.inputs,'$.revision_guidance_version') guidance,
                json_extract(c.inputs,'$.origin.task_id') task,
                json_extract(r.review,'$.verdict') verdict, p.created_at published_at,
                l.superseded_by, e.evaluation, v.status test_status
            FROM skill_package_candidates c
            JOIN skill_package_revision_lineage l ON l.candidate=c.id
            LEFT JOIN skill_package_releases p ON p.candidate=c.id
            LEFT JOIN skill_package_candidate_reviews r ON r.candidate=c.id AND r.digest=c.candidate_digest
            LEFT JOIN skill_package_comparisons e ON e.candidate=c.id AND e.digest=c.candidate_digest
            LEFT JOIN evaluations v ON v.id=e.evaluation
            WHERE json_extract(c.inputs,'$.project_digest')=? AND (c.candidate_digest IS NOT NULL
                OR EXISTS(SELECT 1 FROM skill_package_candidate_history h WHERE h.candidate=c.id))
            ORDER BY c.id DESC LIMIT ?''', (project, limit))
        entries = []
        for row in rows:
            number = row['id']
            inputs = {'revision_guidance_version': row['guidance'] or 0}
            previous = []
            for old in db.execute('''SELECT attempt candidate_attempt,digest candidate_digest,candidate id,
                        json_extract(review,'$.verdict') verdict
                    FROM skill_package_candidate_history WHERE candidate=? ORDER BY attempt''', (number,)):
                previous.append({'attempt': old['candidate_attempt'], 'verdict': old['verdict'],
                                 **saved_reflection(db, old, inputs)})
            entries.append({'revision': number, 'task': row['task'], 'review': row['verdict'],
                            'published_at': row['published_at'], 'superseded': bool(row['superseded_by']),
                            'evaluation': row['evaluation'], 'evaluation_status': row['test_status'],
                            'version': version_state(db, number), 'previous': previous,
                            **saved_reflection(db, row, inputs)})
        return entries


def revision_targets(store, project_key, action):
    project = sha256(project_key.encode()).hexdigest()
    with store.session() as db:
        return [dict(row) for row in db.execute('''SELECT c.id, s.alias name,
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
