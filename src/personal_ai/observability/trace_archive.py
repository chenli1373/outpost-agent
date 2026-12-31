"""Cold leaf blocks in the same database. Keep the first operation as a stable ordering anchor."""
import hashlib
import json
import sqlite3
import zlib


def unpack(anchor, payload, digest):
    try:
        decoder = zlib.decompressobj()
        raw = decoder.decompress(payload, 1024 * 1024)
        if not decoder.eof or decoder.unused_data:
            raise ValueError
        if hashlib.sha256(raw).digest() != digest:
            raise ValueError
        rows = json.loads(raw)
        if not isinstance(rows, list) or not rows or rows[0] != anchor:
            raise ValueError
        if any(not isinstance(r, dict) or r.get('trace_id') != anchor['trace_id']
               or r.get('task_id') != anchor['task_id'] for r in rows):
            raise ValueError
        return rows[1:]
    except (ValueError, KeyError, TypeError, zlib.error) as exc:
        raise sqlite3.DatabaseError('追踪归档校验失败') from exc


def verify_blocks(db):
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='trace_blocks'").fetchone():
        for row in db.execute("""SELECT o.*,b.payload,b.digest FROM trace_blocks b
                JOIN trace_operations o ON o.operation_id=b.anchor"""):
            item = dict(row)
            payload, digest = item.pop('payload'), item.pop('digest')
            unpack(item, payload, digest)


def _blocks(db, after):
    # The cursor is only a scan hint. A restart/VACUUM may repeat a window but not a block.
    if db.execute("SELECT count(*) FROM sqlite_schema WHERE name IN ('runtime_tasks','trace_blocks')").fetchone()[0] != 2:
        return 0, []
    rows = db.execute("""SELECT o.rowid AS position,o.*,
        (o.kind='runtime_event' AND o.status='recorded' AND o.error_category IS NULL
         AND length(o.summary)<256 AND o.event_key IS NULL AND o.created_at < datetime('now','-30 days')
         AND t.status='completed' AND e.type=o.summary AND e.task_id=o.task_id
         AND NOT EXISTS (SELECT 1 FROM trace_operations c WHERE c.parent_operation_id=o.operation_id)
         AND NOT EXISTS (SELECT 1 FROM trace_blocks b WHERE b.anchor=o.operation_id)) AS eligible
        FROM trace_operations o LEFT JOIN runtime_tasks t ON t.id=o.task_id
        LEFT JOIN runtime_events e ON e.id=o.receipt AND o.kind='runtime_event'
        WHERE o.rowid>? ORDER BY o.rowid LIMIT 256""", (after,)).fetchall()
    groups = []
    current = None
    for row in rows:
        key = (row['trace_id'], row['task_id'], row['attempt_id']) if row['eligible'] else None
        if key and key != current:
            groups.append([])
        current = key
        if key:
            groups[-1].append({k: row[k] for k in row.keys() if k not in ('position','eligible')})
    return rows[-1]['position'] if len(rows) == 256 else 0, [g for g in groups if len(g) >= 4]


def archive_batch(db, after=0, *, preview=True):
    # Preview takes no write lock; execution never trusts the preview's candidate list.
    if not preview:
        db.execute('BEGIN IMMEDIATE')
    cursor, groups = _blocks(db, after)
    if not preview:
        for rows in groups:
            raw = json.dumps(rows, separators=(',', ':')).encode()
            payload = zlib.compress(raw, 1)
            digest = hashlib.sha256(raw).digest()
            unpack(rows[0], payload, digest)
            db.execute('INSERT INTO trace_blocks(anchor,payload,digest) VALUES(?,?,?)',
                       (rows[0]['operation_id'], payload, digest))
            db.executemany('DELETE FROM trace_operations WHERE operation_id=?',
                           [(r['operation_id'],) for r in rows[1:]])
    return cursor, sum(len(g)-1 for g in groups)
