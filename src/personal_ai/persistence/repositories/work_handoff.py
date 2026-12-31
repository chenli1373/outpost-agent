"""Bind Worker replies to frozen deliverables without transferring file contents or paths."""
from hashlib import sha256
import json

from ..database import StateConflict


class DependencyOutputConflict(StateConflict):
    """Two prerequisites describe different contents for one project file."""


def manifest(db, task, session, outputs):
    """One entry per captured artifact. A bundle may satisfy several output slots."""
    if not outputs:
        return []
    rows = db.execute('''SELECT a.id,a.kind,coalesce(f.path,b.delivery_root) AS target,
            coalesce(f.sha256,b.sha256) AS digest, coalesce(f.content,b.content) AS content
        FROM runtime_artifacts a
        LEFT JOIN runtime_file_snapshots f ON a.kind='runtime_file' AND f.artifact_id=a.id
        LEFT JOIN runtime_script_snapshots b ON a.kind='runtime_script_bundle' AND b.artifact_id=a.id
        JOIN runtime_tool_calls c ON c.id=coalesce(f.tool_record_id,b.tool_record_id) AND c.status='ok'
            AND c.task_id=a.task_id AND c.session_id=a.session_id
        WHERE a.task_id=? AND a.session_id=? AND a.status IN ('ready','accepted')
            AND a.id IN (SELECT value FROM json_each(?)) ORDER BY a.id''', (task, session, json.dumps(outputs)))
    result = []
    for row in rows:
        if sha256(row['content']).hexdigest() != row['digest']:
            raise StateConflict('来源成果快照已变化，不能继续引用。')
        item = dict(artifact_id=row['id'], kind=row['kind'], sha256=row['digest'])
        if row['kind'] == 'runtime_file':
            item['target'] = sha256(row['target'].encode()).hexdigest()
        result.append(item)
    if len(result) != len(set(outputs)):
        raise StateConflict('来源成果不完整，请重新核对原任务和版本。')
    return result


def validate_join(db, refs):
    """Compare concrete targets, not basenames, prose or timestamps. Old packets are read-only."""
    targets = {}
    for ref in refs:
        row = db.execute("""SELECT e.detail FROM runtime_events e JOIN runtime_artifacts a
                ON a.id=? AND a.task_id=e.task_id AND a.session_id=e.session_id
            WHERE e.task_id=? AND e.type='worker_handoff' AND json_extract(e.detail,'$.artifact_id')=a.id
            ORDER BY e.id DESC LIMIT 1""", (ref['artifact_id'], ref['task_id'])).fetchone()
        if not row:
            continue
        for item in json.loads(row[0]).get('manifest', []):
            target = item.get('target')
            if target and targets.setdefault(target, item['sha256']) != item['sha256']:
                raise DependencyOutputConflict('多个前置任务对同一文件交付了不同版本。')
