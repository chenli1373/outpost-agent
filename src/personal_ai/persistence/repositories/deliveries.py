"""从任务事件还原本地交付记录。查询不打开文件，也不触发归档。"""

import json


def archive_states(db, task_ids):
    """同一次冲突处理可能覆盖多个版本。没有产物编号的失败属于交付目录。"""
    states = {}
    rows = db.execute("""SELECT task_id,type,detail FROM runtime_events
        WHERE task_id IN (SELECT value FROM json_each(?)) AND type IN
        ('project_archive_failed','project_artifact_archived','project_archive_retried',
         'delivery_conflict_resolved') ORDER BY id""", (json.dumps(task_ids),))
    for row in rows:
        task = row['task_id']
        detail = json.loads(row['detail'])
        key = task, detail.get('artifact_id')
        if row['type'] == 'delivery_conflict_resolved':
            for number in detail['artifact_ids']:
                states[task, number] = (detail['decision'], None)
        elif row['type'] == 'project_archive_failed':
            states[key] = ('conflict' if detail.get('conflict') else 'failed', detail)
        elif row['type'] == 'project_archive_retried':
            states.pop(key, None)
        else:
            states[key] = ('saved', None)
    return states


def pending_deliveries(store):
    with store.session() as db:
        db.execute('BEGIN')
        tasks = [row[0] for row in db.execute("""SELECT DISTINCT t.id FROM runtime_tasks t
            JOIN runtime_events e ON t.id=e.task_id WHERE e.type='project_archive_failed'
            AND t.session_deleted_at IS NULL AND t.session_archived=0
            AND t.status NOT IN ('running','paused') ORDER BY t.id""")]
        return [{'task_id': task, 'artifact_id': number, 'state': state}
                for (task, number), (state, failure) in archive_states(db, tasks).items() if failure is not None]


def delivery_history(store, *, before=None, limit=20):
    with store.session() as db:
        db.execute('BEGIN')
        rows = db.execute("""SELECT a.task_id,a.id AS artifact_id,a.version,a.kind,a.created_at,
            (SELECT count(*) FROM runtime_artifact_notes n WHERE n.artifact_id=a.id) AS note_count,
            (r.artifact_id IS NOT NULL OR f.artifact_id IS NOT NULL) AS reviewed,
            EXISTS (SELECT 1 FROM runtime_events e WHERE e.task_id=a.task_id AND e.type='artifact_accepted'
                    AND json_extract(e.detail,'$.artifact_id')=a.id) AS accepted
            FROM runtime_artifacts a JOIN runtime_tasks t ON t.id=a.task_id
            LEFT JOIN runtime_reply_reviews r ON r.artifact_id=a.id
            LEFT JOIN runtime_file_reviews f ON f.artifact_id=a.id
            WHERE t.session_deleted_at IS NULL AND t.session_archived=0 AND a.kind != 'runtime_edit_snapshot' AND a.id < ?
            ORDER BY a.id DESC LIMIT ?""", (before if before is not None else 2**63-1, limit + 1)).fetchall()
        states = archive_states(db, sorted({row['task_id'] for row in rows}))
        items = []
        for row in rows[:limit]:
            state, _ = states.get((row['task_id'], row['artifact_id']), ('generated', None))
            items.append(dict(row) | {'state': state, 'accepted': bool(row['accepted']),
                                      'reviewed': bool(row['reviewed'])})
        return {'items': items, 'next_before': items[-1]['artifact_id'] if len(rows) > limit else None}
