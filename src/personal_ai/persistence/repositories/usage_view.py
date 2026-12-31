"""从调用记录投影用量。Trace 只提供时间，不将其计作额外调用。"""
from datetime import datetime, timezone
import json

from ...domain.execution_timeline import EVENTS, timeline

from ..database import Store


def summarize(rows):
    summary = Store.call_usage(rows)
    if not rows:
        status = 'unknown'
    elif summary['tokens'] is not None:
        status = 'reported'
    elif any(r['pending'] for r in rows):
        status = 'pending'
    else:
        status = 'partial' if summary['reported_tokens'] is not None else 'unknown'
    return dict(summary, token_status=status)


def conversation_calls(db, owner, *, main):
    column, other = ('main_session_id', 'proactive_session_id') if main else ('proactive_session_id', 'main_session_id')
    calls = [dict(row) for row in db.execute(f'''SELECT 'dispatch:'||c.id AS call_id,
            g.id AS generation_id,g.message_id,g.source,c.stage,c.model,c.tokens,c.tokens_partial,
            c.token_usage,c.elapsed_seconds,c.stop_reason='pending' AS pending,
            (SELECT strftime('%Y-%m-%dT%H:%M:%SZ',min(o.created_at)) FROM trace_operations o
             WHERE o.kind='dispatch' AND o.receipt=c.id) AS started_at
        FROM main_conversation_generations g JOIN model_calls c ON c.owner=g.id AND c.kind='main_conversation'
        WHERE g.{column}=? AND g.{other} IS NULL ORDER BY c.id''', (owner,))]

    if main:
        calls.extend(dict(r) for r in db.execute("""SELECT 'dispatch:'||c.id AS call_id,
            NULL AS generation_id,n.receipt AS message_id,'work_reply' AS source,c.stage,c.model,c.tokens,
            c.tokens_partial,c.token_usage,c.elapsed_seconds,c.stop_reason='pending' AS pending,m.created_at AS started_at
            FROM model_calls c JOIN work_notice_state n ON n.message=c.attempt
            JOIN main_conversation_messages m ON m.id=n.message AND m.session_id=c.owner
            WHERE c.kind='work_reply' AND c.owner=? ORDER BY c.id""", (owner,)))
    return calls


def daily_usage(db, day):
    """跨空间只返回数字，不暴露其他会话、任务、模型或 Trace 标识。"""
    sources = ["""SELECT CASE WHEN c.kind='work_reply' OR g.main_session_id IS NOT NULL THEN 'main'
            WHEN g.proactive_session_id IS NOT NULL THEN 'companion' ELSE 'system' END AS role,
            c.tokens,c.tokens_partial,c.stop_reason='pending' AS pending,
            (SELECT min(o.created_at) FROM trace_operations o
             WHERE o.kind='dispatch' AND o.receipt=c.id) AS started_at
        FROM model_calls c LEFT JOIN main_conversation_generations g
        ON c.kind='main_conversation' AND g.id=c.owner"""]
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runtime_model_calls'").fetchone():
        sources.append("""SELECT CASE WHEN t.agent_role IN ('main','companion','worker')
            AND NOT EXISTS (SELECT 1 FROM runtime_events e WHERE e.task_id=c.task_id
                AND e.type='context_summary_started' AND json_extract(e.detail,'$.model_call_id')=c.id)
            THEN t.agent_role ELSE 'system' END, c.tokens,c.tokens_partial,c.status='started',c.started_at
            FROM runtime_model_calls c JOIN runtime_tasks t ON t.id=c.task_id""")
    rows = db.execute(f"""SELECT role,tokens,tokens_partial,pending,NULL AS elapsed_seconds
        FROM ({' UNION ALL '.join(sources)}) WHERE date(started_at,'localtime')=?""", (day.isoformat(),))
    groups = {role: [] for role in ('main', 'worker', 'companion', 'system')}
    for row in rows:
        groups[row['role']].append(dict(row))
    return dict(total=summarize([r for group in groups.values() for r in group]),
                roles={role: summarize(group) for role, group in groups.items()})


def conversation_usage(db, owner, *, main, now):
    calls = conversation_calls(db, owner, main=main)
    today = now.astimezone().date()
    dated = [row for row in calls if row['started_at'] and
             datetime.fromisoformat(row['started_at']).astimezone().date() == today]
    latest = db.execute('''SELECT id,message_id,status,started_at FROM main_conversation_generations
        WHERE main_session_id IS ? AND proactive_session_id IS ? ORDER BY id DESC LIMIT 1''',
        (owner if main else None, None if main else owner)).fetchone()
    turn = [row for row in calls if latest and row['generation_id'] == latest['id']]
    # The newest generation can be a non-model lifecycle event (for example a
    # queued/failed admission). In that case restricting the lookup to the
    # newest generation loses the last valid context snapshot and the UI falls
    # back to a misleading 0-token empty state. Use the newest persisted
    # snapshot in this conversation instead; its observed_at tells the user
    # exactly when it was measured.
    session_filter = 'g.main_session_id=? AND g.proactive_session_id IS NULL' if main else \
                     'g.main_session_id IS NULL AND g.proactive_session_id=?'
    snapshot = db.execute(f"""SELECT c.context_view,c.model FROM model_calls c
        JOIN main_conversation_generations g ON g.id=c.owner
        WHERE c.kind='main_conversation' AND {session_filter}
          AND c.context_view IS NOT NULL ORDER BY c.id DESC LIMIT 1""", (owner,)).fetchone()
    view = None
    if snapshot and snapshot['context_view']:
        view = dict(json.loads(snapshot['context_view']), model=snapshot['model'])
    return dict(version=1, context_view=view, **({'global_today': daily_usage(db, today)} if main else {}),
                session_id=owner, role='main' if main else 'companion',
                as_of=now.isoformat(), session=summarize(calls), today=summarize(dated),
                undated_calls=sum(not r['started_at'] for r in calls),
                latest=dict(latest) | summarize(turn) if latest else None,
                calls=[{k:v for k,v in row.items() if k != 'token_usage'} for row in turn])


def task_usage(db, task_id):
    """一次物理调用只出现一次，压缩与审批独列，不从任务总量倒推本轮。"""
    task = db.execute('''SELECT input_revision,status FROM runtime_tasks WHERE id=?
        AND session_deleted_at IS NULL AND session_archived=0''', (task_id,)).fetchone()
    if not task:
        raise KeyError(task_id)
    calls = [dict(r) for r in db.execute('''WITH summaries AS (
        SELECT json_extract(detail,'$.model_call_id') AS id FROM runtime_events
        WHERE task_id=:task AND type='context_summary_started')
        SELECT 'runtime:'||c.id AS call_id,c.started_at,c.finished_at,c.status='started' AS pending,
            c.tokens,c.tokens_partial,c.token_usage,s.attempt_id,c.session_id,
            json_extract(c.model_selection,'$.model') AS model,
            json_extract(e.detail,'$.task_revision') AS revision,
            CASE WHEN c.id IN (SELECT id FROM summaries) THEN 'summary' ELSE 'worker' END AS role,
            max(0,(julianday(c.finished_at)-julianday(c.started_at))*86400) AS elapsed_seconds
        FROM runtime_model_calls c JOIN runtime_sessions s ON s.id=c.session_id AND s.task_id=c.task_id
        LEFT JOIN runtime_events e ON e.id=c.input_event_id AND e.task_id=c.task_id AND e.type='user_message'
        WHERE c.task_id=:task ORDER BY c.id''', {'task': task_id})]
    reviews = [dict(r) for r in db.execute('''SELECT 'dispatch:'||id AS call_id,'approval' AS role,
        model,tokens,tokens_partial,token_usage,elapsed_seconds,stop_reason='pending' AS pending,
        (SELECT strftime('%Y-%m-%dT%H:%M:%SZ',min(created_at)) FROM trace_operations
         WHERE kind='dispatch' AND receipt=c.id) AS started_at
        FROM model_calls c WHERE kind='approval_review' AND owner=? ORDER BY id''', (task_id,))]
    revision = task['input_revision']
    events = db.execute('''SELECT type,created_at,json_extract(detail,'$.status') AS status FROM runtime_events
        WHERE task_id=? AND type IN (SELECT value FROM json_each(?)) ORDER BY id''', (task_id, json.dumps(EVENTS)))
    timing = timeline(events, task['status'], datetime.now(timezone.utc))
    return dict(version=1, task_id=task_id, revision=revision, total=summarize(calls), timeline=timing,
                current=summarize([r for r in calls if revision and r['revision'] == revision]),
                summaries=summarize([r for r in calls if r['role'] == 'summary']), approvals=summarize(reviews),
                calls=[{k:v for k,v in row.items() if k != 'token_usage'} for row in calls + reviews])
