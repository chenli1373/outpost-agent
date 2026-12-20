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


PRACTICE_NOTICE = ('这项建议依据的工作、反馈或学习权限已变化，已暂停使用。'
                   '可以说“查看记忆建议”重新核对，或用新的成果单独提出改进。')


def record_source(db, evidence):
    owner = WorkContext._current(db)
    db.execute('INSERT OR IGNORE INTO skill_practice_sources(evidence,owner,work) VALUES (?,?,?)',
               (evidence, owner, work_items.focus(db, owner)))


def invalid_practices(db, root, project):
    """按提交时的范围复核，也检查提交之后从该范围接续的会话。"""
    records = db.execute('''SELECT r.candidate,r.evidence,s.owner,s.work,c.parent,
            json_extract(c.inputs,'$.origin.task_id') task, json_extract(c.inputs,'$.artifact_id') artifact
        FROM skill_package_revision_lineage l JOIN skill_practice_receipts r ON r.candidate=l.candidate
        JOIN skill_package_candidates c ON c.id=l.candidate
        LEFT JOIN skill_practice_sources s ON s.evidence=r.evidence WHERE l.root=?''', (root,))
    invalid = set()
    reports = {}
    for row in records:
        origin, work = row['owner'], row['work']
        if origin is None:
            invalid.add(row['candidate'])
            continue

        def get_report(owner):
            key = owner, work
            if key not in reports:
                reports[key] = WorkContext.patterns_for(db, owner, work)
            return reports[key]

        original = get_report(origin)
        group = next((item for item in original['items']
                      if original.get('project') == project
                      and WorkContext.method_revision(0, project, item) == row['evidence']), None)
        if not group:
            invalid.add(row['candidate'])
            continue
        target = (row['task'], row['artifact'], row['parent'])
        if not any((item['task'], item['artifact'], item['version']) == target
                   for item in targets(db, project, group)):
            invalid.add(row['candidate'])
            continue

        # 交接快照必须包含原始证据形成之后的消息。更早创建的分支不能否决该建议。
        anchors, exceptions = WorkContext.method_sources(group)
        source = next((item for item in group['support'] if item['artifact'] == row['artifact']), None)
        if source is None:
            invalid.add(row['candidate'])
            continue
        evidence = anchors + exceptions + [source]
        tasks = json.dumps([item['task'] for item in evidence])
        receipt = db.execute("""SELECT max(t.receipt) FROM main_work_tasks t
            JOIN main_conversation_messages m ON m.id=t.receipt WHERE m.session_id=?
            AND t.task IN (SELECT value FROM json_each(?))""", (origin, tasks)).fetchone()[0]
        through = max(receipt or 0, max(item['message'] for item in evidence))
        owners = [origin]
        owners.extend(item[0] for item in db.execute(
            'SELECT owner FROM main_work_sources WHERE origin=? AND through>=?', (origin, through)))
        for owner in dict.fromkeys(owners):
            report = get_report(owner)
            current = next((item for item in report['items']
                            if report.get('project') == project
                            and WorkContext.method_revision(0, project, item) == row['evidence']), None)
            if not current or not any((item['task'], item['artifact'], item['version']) == target
                                      for item in targets(db, project, current)):
                invalid.add(row['candidate'])
                break
    return invalid


def pending_source(db, project, group):
    """只允许补认当前可见的原始成果，已发布或已被替换的建议不重新激活。"""
    evidence = WorkContext.method_revision(0, project, group)
    row = db.execute('''SELECT c.id,c.parent,c.inputs FROM skill_practice_receipts r
        JOIN skill_package_candidates c ON c.id=r.candidate
        JOIN skill_package_revision_lineage l ON l.candidate=c.id
        LEFT JOIN skill_practice_sources s ON s.evidence=r.evidence
        LEFT JOIN skill_package_releases p ON p.candidate=c.id
        LEFT JOIN skill_package_revision_controls a ON a.candidate=c.id
        WHERE r.evidence=? AND s.evidence IS NULL AND p.candidate IS NULL AND l.superseded_by IS NULL
        AND COALESCE(a.authorized,0)=0''', (evidence,)).fetchone()
    if row is None:
        return None
    inputs = json.loads(row['inputs'])
    target = inputs['origin']['task_id'], inputs['artifact_id'], row['parent']
    if inputs['project_digest'] == project and any((item['task'], item['artifact'], item['version']) == target
                                                 for item in targets(db, project, group)):
        return dict(id=row['id'], artifact=target[1], feedback=inputs.get('feedback_history', [inputs['feedback']])[-1])


def confirm_source(store, project, revision, candidate):
    with store.session() as db:
        db.execute('BEGIN IMMEDIATE')
        owner = WorkContext._current(db)
        report = WorkContext.patterns_for(db, owner, work_items.focus(db, owner))
        if report.get('project') == project:
            for group in report['items']:
                if group['revision'] != revision:
                    continue
                pending = pending_source(db, project, group)
                if pending and pending['id'] == candidate:
                    record_source(db, WorkContext.method_revision(0, project, group))
                    return {'id': candidate}
        raise StateConflict('原建议或学习范围已变化，请重新查看记忆建议。')
