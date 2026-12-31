"""Resolve a verified chain of edits to one reviewed inverse. A checkpoint never grants write access."""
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
    steps: int

    def matches(self, preview):
        return bool(preview and preview.get('before_sha256') == self.before
                    and preview.get('after_sha256') == self.after)


def _version_outputs(db, task, session, version, through):
    from .work_snapshot import verified_delivery

    row = db.execute("""SELECT json_extract(e.detail,'$.task_revision') FROM runtime_artifacts a
        JOIN runtime_events e ON e.task_id=a.task_id AND e.session_id=a.session_id
            AND e.type='artifact_written' AND json_extract(e.detail,'$.artifact_id')=a.id
        WHERE a.task_id=? AND a.session_id=? AND a.kind='runtime_response' AND a.version=?
            AND a.status IN ('ready','accepted') AND a.id<=?""", (task, session, version, through)).fetchone()
    if not row or not row[0]:
        return set()
    return {number for _, number in verified_delivery(db, task, row[0]).matched}


def previous(runtime, task, session, path, *, target=None):
    # Find the last mutation first, then validate it. Never skip a newer write,
    # a pending operation or a missing snapshot to get to an older version.
    with runtime.store.session() as db:
        db.execute('BEGIN')
        detail = runtime.latest_input_detail(session, db=db)
        if not detail.get('followup') or not detail.get('requires_file'):
            return None
        if db.execute('''SELECT 1 FROM runtime_tool_calls WHERE task_id=? AND side_effect!='none'
                AND (status='dispatched' OR (status='unknown' AND resolution IS NULL))''', (task,)).fetchone():
            return None
        outputs = set()
        if target not in (None, 'start'):
            if type(target) is not int or not 1 <= target <= 2**31 - 1:
                return None
            outputs = _version_outputs(db, task, session, target, detail['through_artifact'])
            if not outputs:
                return None
        rows = db.execute('''SELECT c.id,c.status,c.tool,p.preview,f.content,f.sha256,s.original,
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
                AND json_extract(p.preview,'$.path')=? ORDER BY c.id DESC''',
            (path, task, session, path))
        # Stream snapshots. A historical delivery must be reached along the
        # exact same byte chain, not just have a matching name or current hash.
        head = last = None
        steps = 0
        for row in rows:
            if (row['status'] != 'ok' or not row['output'] or row['output'] > detail['through_artifact']
                    or not row['content'] or sha256(row['content']).hexdigest() != row['sha256']):
                return None
            preview = json.loads(row['preview'])
            if row['sha256'] != preview.get('after_sha256') or (last and last['before_sha256'] != row['sha256']):
                return None
            if row['output'] in outputs:
                break
            if (row['tool'] != 'edit' or not row['original']
                    or sha256(row['original']).hexdigest() != preview.get('before_sha256')):
                return None
            head = head or row
            last = preview
            source, original = row['id'], row['original']
            steps += 1
            if target is None:
                break
        else:
            if target != 'start':
                return None
        if not head:
            return None
        try:
            return InverseEdit(source, head['sha256'], last['before_sha256'],
                               head['content'].decode('utf-8-sig'), original.decode('utf-8-sig'), steps)
        except UnicodeDecodeError:
            return None
