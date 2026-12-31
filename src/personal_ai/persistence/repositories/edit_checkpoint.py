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
    boundary: int | None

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


def previous(runtime, task, session, path, *, target=None, restore_state=False):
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
        boundary = None
        if restore_state:
            boundary = task_boundary(db, task, session, target, detail['through_artifact'])
            if boundary is None:
                return None
            # Every edit in a joint request must select the same task snapshot.
            if db.execute("""SELECT 1 FROM runtime_tool_calls c JOIN runtime_edit_previews p ON p.tool_record_id=c.id
                    JOIN runtime_model_calls m ON m.id=c.model_call_id
                    WHERE c.task_id=? AND c.session_id=? AND c.status!='denied'
                    AND m.input_event_id=(SELECT max(id) FROM runtime_events WHERE session_id=? AND type='user_message')
                    AND json_extract(p.preview,'$.restore_state') IS NOT NULL
                    AND json_extract(p.preview,'$.restore_state')!=?""", (task, session, session, boundary)).fetchone():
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
                               head['content'].decode('utf-8-sig'), original.decode('utf-8-sig'), steps, boundary)
        except UnicodeDecodeError:
            return None


def task_boundary(db, task, session, target, through):
    """Resolve a delivered result to its immutable transcript position, not a turn number."""
    if target == 'start':
        return 0
    row = db.execute("""SELECT m.id FROM runtime_artifacts a JOIN runtime_messages m
        ON m.session_id=a.session_id AND a.content_ref='runtime-message://'||m.id AND m.role='assistant'
        WHERE a.task_id=? AND a.session_id=? AND a.version=? AND a.id<=?
            AND a.kind='runtime_response' AND a.status IN ('ready','accepted')""",
        (task, session, target, through)).fetchone()
    return row[0] if row else None


def commit_state(runtime, db, task, session, outputs, message, version):
    """Only a reviewed edit which actually passed delivery can change the continuation."""
    if not outputs:
        return
    rows = db.execute("""SELECT c.id,p.preview FROM runtime_file_snapshots f
        JOIN runtime_tool_calls c ON c.id=f.tool_record_id AND c.status='ok' AND c.tool='edit'
        JOIN runtime_edit_previews p ON p.tool_record_id=c.id
        JOIN runtime_model_calls m ON m.id=c.model_call_id
        WHERE c.task_id=? AND c.session_id=? AND f.artifact_id IN (SELECT value FROM json_each(?))
            AND m.input_event_id=(SELECT max(id) FROM runtime_events WHERE session_id=? AND type='user_message')
            AND json_extract(p.preview,'$.restore_state') IS NOT NULL""", (task, session, json.dumps(outputs), session))
    for call, preview in rows:
        data = json.loads(preview)
        runtime._event(db, task, session, 'worker_state_restored', {
            'tool_record_id': call, 'source_version': data['restore_target'], 'version': version,
            'baseline': data['restore_state'], 'through': message})
        # A compacted view may include superseded constraints. Keep its audit
        # checkpoint but rebuild the next effective context from the active branch.
        db.execute('DELETE FROM runtime_context_views WHERE session_id=?', (session,))
        break


def inactive_ranges(db, session, through=None):
    """Walk the active ancestry. Restoring a prior branch can reselect an earlier result."""
    gaps = []
    for row in db.execute("""SELECT detail FROM runtime_events WHERE session_id=?
            AND type='worker_state_restored' ORDER BY id DESC""", (session,)):
        event = json.loads(row[0])
        if through is None or event['through'] <= through:
            gaps.append((event['baseline'], event['through']))
            through = event['baseline']
    return gaps


def active(row, gaps):
    # Current policy snapshots always win. Never replay old tool data, approvals
    # or hooks when re-entering a checkpoint; the live file may have changed.
    if not gaps or row['role'] == 'system' or row['id'] > gaps[0][1]:
        return True
    return row['role'] in ('user', 'assistant') and not any(lo < row['id'] <= hi for lo, hi in gaps)
