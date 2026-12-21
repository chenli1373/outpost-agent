"""MCP event bridge: verified facts become candidates, never implicit executions."""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
from hmac import compare_digest
import json
import inspect
from typing import Any, Iterable

from ...observability.trace_context import _safe_summary, start


def _now():
    return datetime.now(timezone.utc).isoformat()


def _dedupe_key(server, account, event_type, source_id):
    value = json.dumps([server, account, event_type, source_id], ensure_ascii=False, separators=(',', ':'))
    return sha256(value.encode()).hexdigest()


def _bounded_payload(payload):
    if not isinstance(payload, dict):
        raise ValueError('MCP event payload must be an object')
    # Event plane stores a bounded normalized summary, never an arbitrary transcript.
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    if len(encoded) > 8000:
        raise ValueError('MCP event payload exceeds the 8000 character limit')
    return json.loads(encoded)


def _bounded_json(value, label, limit):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    if len(encoded) > limit:
        raise ValueError(f'{label} exceeds the {limit} character limit')
    return encoded


class McpEventPlane:
    def __init__(self, store):
        self.store = store

    def register_server(self, *, name: str, version: str = 'unknown', identity: str = '',
                        capabilities: dict[str, Any] | None = None, webhook_token: str | None = None) -> dict[str, Any]:
        name, identity = _safe_summary(name), _safe_summary(identity)
        if not name or ':' in name:
            raise ValueError('MCP server name is invalid')
        capabilities = capabilities or {}
        if webhook_token is not None and (not isinstance(webhook_token, str) or not webhook_token.strip()):
            raise ValueError('MCP webhook token must be a non-empty string')
        webhook_digest = sha256(webhook_token.encode()).hexdigest() if webhook_token is not None else None
        if not isinstance(capabilities, dict):
            raise ValueError('MCP capabilities must be an object')
        capabilities_json = _bounded_json(capabilities, 'MCP capabilities', 4000)
        with self.store.session() as db:
            db.execute('''INSERT INTO mcp_servers(name,version,identity,capabilities_json,webhook_token_digest,status,updated_at)
                         VALUES (?,?,?,?,?,?,?)
                         ON CONFLICT(name) DO UPDATE SET version=excluded.version,identity=excluded.identity,
                         capabilities_json=excluded.capabilities_json,
                         webhook_token_digest=coalesce(excluded.webhook_token_digest,mcp_servers.webhook_token_digest),
                         status='active',updated_at=excluded.updated_at''',
                       (name, _safe_summary(version) or 'unknown', identity or '',
                        capabilities_json, webhook_digest, 'active', _now()))
            return dict(db.execute('SELECT * FROM mcp_servers WHERE name=?', (name,)).fetchone())

    def revoke_server(self, name: str, *, reason='revoked'):
        with self.store.session() as db:
            changed = db.execute("UPDATE mcp_servers SET status='revoked',updated_at=? WHERE name=? AND status='active'",
                                 (_now(), name)).rowcount
            if not changed:
                raise KeyError(name)
            db.execute("UPDATE mcp_events SET status='withdrawn',failure_reason=?,updated_at=? WHERE server=? AND status IN ('candidate','awaiting_approval','accepted')",
                       (_safe_summary(reason), _now(), name))
            return dict(db.execute('SELECT * FROM mcp_servers WHERE name=?', (name,)).fetchone())

    def _ingest_in_transaction(self, db, *, server: str, account: str, event_type: str,
                               source_id: str, payload=None, trace_id=None,
                               permission_snapshot=None, cursor=None):
        required = (server, account, event_type, source_id)
        if any(not isinstance(value, str) or not value.strip() for value in required):
            raise ValueError('MCP event requires server, account, type and source id')
        payload = _bounded_payload(payload or {})
        if permission_snapshot is not None and not isinstance(permission_snapshot, dict):
            raise ValueError('permission snapshot must be an object')
        permission_json = _bounded_json(permission_snapshot or {}, 'MCP permission snapshot', 2000)
        key = _dedupe_key(server, account, event_type, source_id)
        registered = db.execute("SELECT status FROM mcp_servers WHERE name=?", (server,)).fetchone()
        if registered is None or registered['status'] != 'active':
            raise PermissionError('MCP server is not registered or has been revoked')
        existing = db.execute('SELECT * FROM mcp_events WHERE dedupe_key=?', (key,)).fetchone()
        if existing is not None:
            return dict(existing) | {'duplicate': True}
        if trace_id is None:
            trace_id = start(db, 'mcp_evt_' + key, 'mcp_event')
        event_id = db.execute("""INSERT INTO mcp_events(server,account,event_type,source_id,dedupe_key,payload_json,
                     permission_snapshot_json,trace_id,status,created_at,updated_at)
                     VALUES (?,?,?,?,?,?,?,?,?,?,?) RETURNING id""",
                   (server, account, event_type, source_id, key,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True)[:8000],
                    permission_json, trace_id,
                    'candidate', _now(), _now())).fetchone()[0]
        db.execute("""INSERT INTO trace_operations(trace_id,kind,receipt,status,summary,error_category)
                      VALUES (?,?,?,?,?,NULL)""",
                   (trace_id, 'mcp_event', event_id, 'candidate', event_type))
        return dict(db.execute('SELECT * FROM mcp_events WHERE id=?', (event_id,)).fetchone()) | {'duplicate': False}

    @staticmethod
    def _save_cursor(db, server, account, cursor):
        if cursor is None:
            return
        if not isinstance(cursor, str) or not cursor.strip():
            raise ValueError('MCP cursor must be a non-empty string')
        db.execute("""INSERT INTO mcp_cursors(server,account,cursor,updated_at) VALUES (?,?,?,?)
                      ON CONFLICT(server,account) DO UPDATE SET cursor=excluded.cursor,updated_at=excluded.updated_at""",
                   (server, account, _safe_summary(cursor), _now()))

    def ingest(self, *, server: str, account: str, event_type: str, source_id: str,
               payload: dict[str, Any] | None = None, trace_id: str | None = None,
               permission_snapshot: dict[str, Any] | None = None, cursor: str | None = None) -> dict[str, Any]:
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            result = self._ingest_in_transaction(db, server=server, account=account, event_type=event_type,
                                                 source_id=source_id, payload=payload, trace_id=trace_id,
                                                 permission_snapshot=permission_snapshot)
            self._save_cursor(db, server, account, cursor)
            return result

    def ingest_batch(self, *, server, account, events: Iterable[dict[str, Any]], cursor=None):
        # Validate the complete envelope before opening the write transaction, then
        # insert every event and the cursor atomically. No partial batch can survive.
        batch = list(events)
        for event in batch:
            if not isinstance(event, dict):
                raise ValueError('MCP batch event must be an object')
            for key in ('event_type', 'source_id'):
                if not isinstance(event.get(key), str) or not event[key].strip():
                    raise ValueError(f'MCP batch event requires {key}')
            if event.get('payload') is not None and not isinstance(event['payload'], dict):
                raise ValueError('MCP batch event payload must be an object')
            if event.get('permission_snapshot') is not None and not isinstance(event['permission_snapshot'], dict):
                raise ValueError('MCP batch permission snapshot must be an object')
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            results = [self._ingest_in_transaction(db, server=server, account=account, **event)
                       for event in batch]
            self._save_cursor(db, server, account, cursor)
            return {'events': results, 'cursor': cursor}

    async def poll_once(self, *, server: str, account: str, fetch, permission_snapshot=None):
        """Run one generic cursor poll; ``fetch`` owns only MCP read access.

        The callback receives the last stored cursor and must return
        ``{'events': [...], 'cursor': next_cursor}``. No task or model is
        started here; the result is always candidate events.
        """
        with self.store.session() as db:
            registered = db.execute('SELECT status FROM mcp_servers WHERE name=?', (server,)).fetchone()
        if registered is None or registered['status'] != 'active':
            raise PermissionError('MCP server is not registered or has been revoked')
        previous = self.cursor(server, account)
        result = fetch(previous)
        if inspect.isawaitable(result):
            result = await result
        if not isinstance(result, dict) or not isinstance(result.get('events'), list):
            raise ValueError('MCP poller must return an events array')
        next_cursor = result.get('cursor')
        if next_cursor is not None and not isinstance(next_cursor, str):
            raise ValueError('MCP poll cursor must be a string')
        normalized = []
        for item in result['events']:
            if not isinstance(item, dict):
                raise ValueError('MCP poll event must be an object')
            normalized.append(item | ({'permission_snapshot': permission_snapshot}
                                      if permission_snapshot is not None and 'permission_snapshot' not in item else {}))
        return self.ingest_batch(server=server, account=account, events=normalized, cursor=next_cursor)

    def ingest_webhook(self, *, server: str, account: str, body: dict[str, Any], cursor: str | None = None,
                       token: str | None = None):
        """Normalize one authenticated ingress payload into the same event plane.

        Authentication belongs to the HTTP boundary. This method deliberately
        only validates the normalized event envelope and never dispatches a
        model or creates a task.
        """
        if not isinstance(body, dict):
            raise ValueError('MCP webhook body must be an object')
        with self.store.session() as db:
            server_row = db.execute('SELECT status,webhook_token_digest FROM mcp_servers WHERE name=?', (server,)).fetchone()
        if server_row is None or server_row['status'] != 'active':
            raise PermissionError('MCP server is not registered or has been revoked')
        if server_row['webhook_token_digest'] is not None:
            if not isinstance(token, str) or not compare_digest(
                    server_row['webhook_token_digest'], sha256(token.encode()).hexdigest()):
                raise PermissionError('MCP webhook token is invalid')
        event_type = body.get('event_type') or body.get('type')
        source_id = body.get('source_id') or body.get('id')
        if not isinstance(event_type, str) or not isinstance(source_id, str):
            raise ValueError('MCP webhook requires event_type/type and source_id/id')
        payload = body.get('payload', body)
        if not isinstance(payload, dict):
            raise ValueError('MCP webhook payload must be an object')
        return self.ingest(server=server, account=account, event_type=event_type,
                           source_id=source_id, payload=payload, cursor=cursor or body.get('cursor'),
                           permission_snapshot=body.get('permission_snapshot'))

    def cursor(self, server, account):
        with self.store.session() as db:
            row = db.execute('SELECT cursor FROM mcp_cursors WHERE server=? AND account=?', (server, account)).fetchone()
            return row['cursor'] if row else None

    def list_events(self, *, status: str | None = None, limit: int = 100):
        with self.store.session() as db:
            query, args = 'SELECT * FROM mcp_events', []
            if status:
                query += ' WHERE status=?'; args.append(status)
            query += ' ORDER BY id DESC LIMIT ?'; args.append(limit)
            return [dict(row) for row in db.execute(query, args)]

    def accept(self, event_id: int, *, approved_by: str = 'user') -> dict[str, Any]:
        with self.store.session() as db:
            row = db.execute('''SELECT e.*,s.status AS server_status FROM mcp_events e
                               JOIN mcp_servers s ON s.name=e.server WHERE e.id=?''', (event_id,)).fetchone()
            if row is None:
                raise KeyError(event_id)
            if row['server_status'] != 'active':
                raise PermissionError('MCP server has been revoked')
            if row['status'] not in {'candidate', 'awaiting_approval'}:
                return dict(row)
            db.execute("UPDATE mcp_events SET status='accepted',approved_by=?,updated_at=? WHERE id=?",
                       (_safe_summary(approved_by) or 'user', _now(), event_id))
            db.execute("UPDATE trace_operations SET status='accepted',finished_at=? WHERE kind='mcp_event' AND receipt=?",
                       (_now(), event_id))
            return dict(db.execute('SELECT * FROM mcp_events WHERE id=?', (event_id,)).fetchone())


    def claim_task(self, event_id: int):
        """Atomically reserve task creation; only one caller may dispatch."""
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM mcp_events WHERE id=?', (event_id,)).fetchone()
            if row is None:
                raise KeyError(event_id)
            if row['status'] == 'task_created':
                return dict(row) | {'already_created': True}
            if row['status'] != 'accepted':
                raise ValueError('MCP 事件必须先经过审批')
            db.execute("UPDATE mcp_events SET status='creating_task',updated_at=? WHERE id=? AND status='accepted'", (_now(), event_id))
            return dict(db.execute('SELECT * FROM mcp_events WHERE id=?', (event_id,)).fetchone()) | {'already_created': False}

    def begin_task(self, event_id: int, *, task_id: int):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM mcp_events WHERE id=?', (event_id,)).fetchone()
            if row is None:
                raise KeyError(event_id)
            if row['status'] == 'task_created':
                return dict(row)
            if row['status'] != 'creating_task':
                raise ValueError('MCP 事件未被当前请求预留')
            db.execute("UPDATE mcp_events SET status='task_created',task_id=?,updated_at=? WHERE id=? AND status='creating_task'",
                       (task_id, _now(), event_id))
            db.execute("UPDATE trace_operations SET status='task_created',task_id=?,finished_at=? WHERE kind='mcp_event' AND receipt=?",
                       (task_id, _now(), event_id))
            return dict(db.execute('SELECT * FROM mcp_events WHERE id=?', (event_id,)).fetchone())

    def mark_execution(self, event_id: int, *, status: str, reason: str | None = None):
        if status not in {'executed', 'delivered', 'failed', 'unknown'}:
            raise ValueError('invalid MCP event execution status')
        with self.store.session() as db:
            changed = db.execute("UPDATE mcp_events SET status=?,failure_reason=?,updated_at=? WHERE id=? AND status IN ('creating_task','task_created','executed','unknown')",
                                 (status, _safe_summary(reason), _now(), event_id)).rowcount
            if changed:
                db.execute("UPDATE trace_operations SET status=?,error_category=?,finished_at=? WHERE kind='mcp_event' AND receipt=?",
                           (status, _safe_summary(reason) if status in {'failed','unknown'} else None, _now(), event_id))
            if not changed:
                raise ValueError('MCP 事件当前状态不允许更新')
            event = dict(db.execute('SELECT * FROM mcp_events WHERE id=?', (event_id,)).fetchone())
        if status in {'failed', 'unknown'}:
            # Store a fact only; classification and RSI remain an independent review step.
            from ...observability.trace_context import BadCaseIntake
            BadCaseIntake(self.store).record_observation(
                source='mcp_event', summary=reason or status, trace_id=event.get('trace_id'),
                task_id=event.get('task_id'), category='mcp_event_execution',
                evidence={'event_id': event_id, 'status': status},
                dedupe_key=f'mcp-event:{event_id}:{status}:{reason or status}')
        return event

    def withdraw(self, event_id: int, reason: str):
        with self.store.session() as db:
            changed = db.execute("UPDATE mcp_events SET status='withdrawn',failure_reason=?,updated_at=? WHERE id=? AND status NOT IN ('executed','delivered')",
                                 (_safe_summary(reason), _now(), event_id)).rowcount
            if changed:
                db.execute("UPDATE trace_operations SET status='withdrawn',error_category='withdrawn',finished_at=? WHERE kind='mcp_event' AND receipt=?",
                           (_now(), event_id))
            if not changed:
                raise ValueError('事件不存在或已完成，不能撤回')
