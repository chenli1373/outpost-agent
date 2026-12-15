"""从重复认可的做法中定位可提交独立反馈的个人技能。"""
import json
from ..persistence.database import StateConflict
from ..persistence.repositories import work_items
from ..persistence.repositories.work_context import WorkContext


def targets(db, project, group):
    sources = {item['artifact']: item for item in group['support']}
    rows = db.execute("""SELECT a.id, t.skill_scope, t.skill_version, a.loaded_skills
        FROM runtime_artifacts a JOIN runtime_tasks t ON a.task_id=t.id
        WHERE a.id IN (SELECT value FROM json_each(?)) AND t.project_digest=?
        AND t.mode='interactive' AND t.status='completed' AND t.session_deleted_at IS NULL
        AND EXISTS (SELECT 1 FROM runtime_model_calls c WHERE c.session_id=a.session_id
                    AND c.task_id=t.id AND c.status='completed') ORDER BY a.id DESC""",
        (json.dumps(list(sources)), project))
    for row in rows:
        if row['skill_scope'] == 'installed':
            versions = [row['skill_version']]
        elif row['skill_scope'] is None:
            versions = dict.fromkeys(item['version'] for item in json.loads(row['loaded_skills'] or '[]'))
        else:
            continue
        for version in versions:
            skill = db.execute("""SELECT l.alias FROM skill_installations i
                JOIN skill_library l ON l.id=i.skill_id JOIN skill_acceptance_rules r ON r.version=i.version
                WHERE i.version=? AND l.category='personal' AND l.removed_at IS NULL
                AND i.status!='rejected' AND (json_extract(i.source,'$.kind') IS NOT 'rsi_candidate'
                OR EXISTS (SELECT 1 FROM skill_package_releases p WHERE p.version=i.version))""",
                (version,)).fetchone()
            if skill:
                source = sources[row['id']]
                yield dict(alias=skill['alias'], version=version, work=source['work'], task=source['task'], artifact=row['id'])


def require_practice(db, project, revision, task, artifact, version, feedback):
    owner = WorkContext._current(db)
    report = WorkContext.patterns_for(db, owner, work_items.focus(db, owner))
    if report.get('project') == project:
        for group in report['items']:
            if group['revision'] != revision:
                continue
            from ..domain.work_events import needs_condition
            if needs_condition(group, feedback):
                raise StateConflict('这条做法也有反例，请说明适用条件。')
            if any((item['task'], item['artifact'], item['version']) == (task, artifact, version)
                   for item in targets(db, project, group)):
                return WorkContext.method_revision(0, project, group)
    raise StateConflict('工作、反馈或学习范围已变化，请重新查看记忆建议。')
