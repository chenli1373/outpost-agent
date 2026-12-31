"""Resolve a single inverse edit. A checkpoint never grants write access."""
from dataclasses import dataclass
from hashlib import sha256
import json


@dataclass(frozen=True)
class InverseEdit:
    source: int
    before: str
    after: str
    old_text: str
    new_text: str

    def matches(self, preview):
        return bool(preview and preview.get('before_sha256') == self.before
                    and preview.get('after_sha256') == self.after)


def previous(runtime, task, session, path):
    # Find the last mutation first, then validate it. Never skip a newer write,
    # a pending operation or a missing snapshot to get to an older version.
    with runtime.store.session() as db:
        db.execute('BEGIN')
        detail = runtime.latest_input_detail(session, db=db)
        if not detail.get('followup') or not detail.get('requires_file'):
            return None
        row = db.execute('''SELECT c.id,c.status,c.tool,p.preview,f.content,f.sha256,s.original,
                a.id AS output,b.id AS checkpoint FROM runtime_tool_calls c
            JOIN runtime_edit_previews p ON p.tool_record_id=c.id
            LEFT JOIN runtime_file_snapshots f ON f.tool_record_id=c.id AND f.path=?
            LEFT JOIN runtime_artifacts a ON a.id=f.artifact_id AND a.task_id=c.task_id
                AND a.session_id=c.session_id AND a.kind='runtime_file' AND a.status IN ('ready','accepted')
            LEFT JOIN runtime_artifacts b ON b.id=json_extract(p.preview,'$.snapshot_artifact_id')
                AND b.task_id=c.task_id AND b.session_id=c.session_id AND b.kind='runtime_edit_snapshot'
                AND b.content_ref='runtime-edit-snapshot://'||c.id AND b.status IN ('ready','accepted')
            LEFT JOIN runtime_edit_snapshots s ON s.artifact_id=b.id
            WHERE c.task_id=? AND c.session_id=? AND c.tool IN ('edit','write') AND c.status!='denied'
                AND json_extract(p.preview,'$.path')=? ORDER BY c.id DESC LIMIT 1''',
            (path, task, session, path)).fetchone()
        if (not row or row['tool'] != 'edit' or row['status'] != 'ok' or not row['output']
                or row['output'] > detail['through_artifact'] or not row['original'] or not row['content']):
            return None
        if db.execute('''SELECT 1 FROM runtime_tool_calls WHERE task_id=? AND side_effect!='none'
                AND (status='dispatched' OR (status='unknown' AND resolution IS NULL))''', (task,)).fetchone():
            return None
    preview = json.loads(row['preview'])
    if (sha256(row['content']).hexdigest() != row['sha256'] or row['sha256'] != preview.get('after_sha256')
            or sha256(row['original']).hexdigest() != preview.get('before_sha256')):
        return None
    try:
        return InverseEdit(row['id'], row['sha256'], preview['before_sha256'],
                           row['content'].decode('utf-8-sig'), row['original'].decode('utf-8-sig'))
    except UnicodeDecodeError:
        return None
