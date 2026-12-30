"""从已核实的 Runtime 状态推导 Main 工作建议。

这里不派发、不修改任务，也不把建议写成消息；只把已有任务和事件压缩成
可解释、可去重的观察结果，供总会话和工作台展示。Companion 不会读取这份投影。
"""
from collections import defaultdict
from difflib import SequenceMatcher
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import re
import sqlite3

from ..database import StateConflict


_ATTENTION = {
    'blocked': ('受阻', '任务当前受阻，需要你处理阻塞原因或补充信息。'),
    'awaiting_user': ('等待你处理', '任务在等待你的补充、选择或授权。'),
    'failed': ('执行失败', '任务最近一次执行失败，建议先核对失败原因和已有产物。'),
    'interrupted': ('已中断', '任务执行被中断，建议确认已有结果后再决定是否继续。'),
}
_ACTIVE = {'pending', 'running', 'paused', 'blocked', 'awaiting_user', 'failed', 'interrupted'}
_TERMINAL = {'completed', 'succeeded', 'cancelled'}


def _practice_suggestions(db, rows, handled):
    """Return only already-evidenced, not-yet-reviewed reusable-process candidates.

    Dreaming owns the semantic extraction and stores only an evidence revision.
    This projection re-verifies that revision against the current Main work scope
    before exposing a suggestion; it never creates a Skill or changes a task.
    """
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='work_practice_candidates'").fetchone():
        return []
    owner_row = db.execute("SELECT session_id FROM proactive_chat_state WHERE id=1").fetchone()
    if not owner_row or not owner_row[0]:
        return []
    try:
        from .work_context import WorkContext
        candidates = db.execute("""
            SELECT c.number,c.version,c.evidence,q.status
            FROM work_practice_candidates c
            JOIN main_dream_queue q ON q.owner=c.owner AND q.number=c.number
            WHERE c.owner=? AND q.status='suggestions'
            ORDER BY c.version DESC,c.number DESC
        """, (owner_row[0],)).fetchall()
    except sqlite3.OperationalError:
        return []
    visible = {int(row['id']): row for row in rows
               if row.get('id') is not None and row.get('permission_state') not in {'expired', 'revoked'}}
    result = []
    seen = set()
    for candidate in candidates:
        try:
            report = WorkContext.patterns_for(db, owner_row[0], int(candidate['number']))
        except (StateConflict, KeyError, TypeError, ValueError):
            continue
        for group in report.get('items', ()):
            if group.get('revision') != candidate['evidence']:
                continue
            task_ids = sorted({int(item['task']) for item in group.get('support', ())
                               if item.get('task') is not None and int(item['task']) in visible})
            if len(task_ids) < 2:
                continue
            key = (candidate['number'], candidate['evidence'])
            if key in seen:
                continue
            seen.add(key)
            method = _text(group.get('method'))
            if not method:
                continue
            item = _suggestion(
                'reusable_process', [visible[task_id] for task_id in task_ids],
                reason=(f'已在 {len(task_ids)} 项已验收工作中核实相同做法“{method}”，'
                        '建议确认是否沉淀为可复用流程；不会自动安装或执行。'),
                label='可复用做法', priority='low',
                evidence={'evidence': candidate['evidence'],
                          'support_count': len(group.get('support', ())),
                          'exception_count': len(group.get('exceptions', ())),
                          'method': method})
            item['method'] = method
            result.append(item)
            handled.update(task_ids)
            break
    return result


def _failure_streak(db, task_id):
    """Count only the trailing failed runtime attempts.

    Historical failures must not keep nagging after a later attempt has started
    or completed. The latest runtime event must therefore be a failed
    ``session_finished`` before a streak is considered active.
    """
    rows = db.execute("""
        SELECT json_extract(detail,'$.status') AS status
        FROM runtime_events
        WHERE task_id=? AND type='session_finished'
        ORDER BY id DESC
    """, (task_id,)).fetchall()
    failure_statuses = {'failed', 'interrupted', 'output_limit', 'context_limit'}
    if not rows or rows[0]['status'] not in failure_statuses:
        return 0
    return next((index for index, row in enumerate(rows)
                 if row['status'] not in failure_statuses), len(rows))


def _current_delivery_conflict(db, task_id):
    """Return whether the latest delivery attempt is still a conflict.

    An old conflict is historical evidence only. A later successful or
    superseding delivery closes the observation and must stop reminders.
    """
    row = db.execute("""
        SELECT status FROM runtime_delivery_attempts
        WHERE task_id=?
        ORDER BY id DESC LIMIT 1
    """, (task_id,)).fetchone()
    return bool(row and row['status'] == 'conflict')


def install(db):
    """Install durable user controls for evidence-backed observations.

    Controls are keyed by the stable observation identity, not by a task status.
    A new evidence revision therefore reappears automatically without changing the
    underlying task or notification state.
    """
    db.execute("""CREATE TABLE IF NOT EXISTS work_observation_controls (
        suggestion_id TEXT PRIMARY KEY,
        dismissed_revision TEXT,
        snoozed_until TEXT,
        updated_at TEXT NOT NULL
    )""")
    columns = {row['name'] for row in db.execute('PRAGMA table_info(work_observation_controls)')}
    if 'notified_revision' not in columns:
        db.execute('ALTER TABLE work_observation_controls ADD COLUMN notified_revision TEXT')
    db.execute('CREATE INDEX IF NOT EXISTS work_observation_snooze ON work_observation_controls(snoozed_until)')


def _now(value=None):
    return value if isinstance(value, datetime) else datetime.now(timezone.utc)


def _revision(item):
    payload = {key: item.get(key) for key in ('kind', 'task_ids', 'titles', 'evidence', 'reason')}
    return sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def control(db, suggestion_id):
    row = db.execute("SELECT * FROM work_observation_controls WHERE suggestion_id=?", (suggestion_id,)).fetchone()
    return dict(row) if row else None


def set_control(db, suggestion_id, revision, action, *, snooze_minutes=None, now=None):
    if not isinstance(suggestion_id, str) or not suggestion_id.startswith('work:') or len(suggestion_id) > 240:
        raise ValueError('无效的工作观察标识')
    if not isinstance(revision, str) or not re.fullmatch(r'[0-9a-f]{64}', revision):
        raise ValueError('无效的工作观察版本')
    if action not in {'snooze', 'dismiss', 'restore'}:
        raise ValueError('未知的工作观察操作')
    current = _now(now)
    if action == 'restore':
        db.execute('DELETE FROM work_observation_controls WHERE suggestion_id=?', (suggestion_id,))
        return None
    until = None
    if action == 'snooze':
        minutes = 60 if snooze_minutes is None else int(snooze_minutes)
        if not 1 <= minutes <= 7 * 24 * 60:
            raise ValueError('稍后提醒时间必须在 1 分钟到 7 天之间')
        until = (current + timedelta(minutes=minutes)).isoformat()
    db.execute("""INSERT INTO work_observation_controls(suggestion_id,dismissed_revision,snoozed_until,updated_at)
        VALUES(?,?,?,?) ON CONFLICT(suggestion_id) DO UPDATE SET
        dismissed_revision=excluded.dismissed_revision,snoozed_until=excluded.snoozed_until,updated_at=excluded.updated_at""",
        (suggestion_id, revision if action == 'dismiss' else None, until, current.isoformat()))
    return control(db, suggestion_id)


def claim_notification(db, item, *, now=None):
    """Claim one evidence revision for an external reminder.

    This is separate from dismiss/snooze: reading a desktop banner must not hide
    the observation from the workbench, and dismissing it must not cancel a task.
    """
    current = _now(now).isoformat()
    row = control(db, item['id'])
    if row and row.get('notified_revision') == item['revision']:
        return False
    if row:
        db.execute('UPDATE work_observation_controls SET notified_revision=?,updated_at=? WHERE suggestion_id=?',
                   (item['revision'], current, item['id']))
    else:
        db.execute("""INSERT INTO work_observation_controls
            (suggestion_id,dismissed_revision,snoozed_until,notified_revision,updated_at)
            VALUES(?,?,?,?,?)""", (item['id'], None, None, item['revision'], current))
    return True


def _controlled(db, item, now):
    row = control(db, item['id'])
    if not row:
        return False
    if row['dismissed_revision'] == item['revision']:
        return True
    until = row['snoozed_until']
    if until:
        try:
            if datetime.fromisoformat(until) > now:
                return True
        except ValueError:
            pass
    return False


def _text(value):
    return re.sub(r'\s+', ' ', str(value or '')).strip()


def _goal_key(row):
    # 目标摘要是派发时已经落库的语义投影，比展示标题更稳定。
    return re.sub(r'[^\w\u4e00-\u9fff]+', '', _text(row.get('summary') or row.get('goal') or row.get('title')).casefold())


def _same_work_goal(left, right):
    if (left.get('project_id') or left.get('directory')) != (right.get('project_id') or right.get('directory')):
        return False
    a, b = _goal_key(left), _goal_key(right)
    return bool(a and b) and (a == b or SequenceMatcher(None, a, b, autojunk=False).ratio() >= 0.82)


def _duplicate_groups(candidates):
    groups = []
    for row in candidates:
        matched = [group for group in groups if any(_same_work_goal(row, other) for other in group)]
        if not matched:
            groups.append([row])
            continue
        target = matched[0]
        target.append(row)
        for other in matched[1:]:
            target.extend(other)
            groups.remove(other)
    return groups

def _title(row):
    value = _text(row['title'] or row['summary'] or f"任务 #{row['id']}")
    # 工作建议进入 Main 上下文，只保留可定位的短标题，原始要求仍在任务详情中。
    return value if len(value) <= 160 else value[:157] + '…'


def _suggestion(kind, rows, *, reason, label, priority='normal', evidence=None):
    task_ids = sorted({int(row['id']) for row in rows})
    return {
        'id': f"work:{kind}:{','.join(map(str, task_ids))}",
        'kind': kind,
        'label': label,
        'priority': priority,
        'task_ids': task_ids,
        'titles': [_title(row) for row in rows],
        'reason': reason,
        'evidence': evidence or {},
        # 建议是观察，不是操作指令；客户端不得据此自动执行。
        'actionable': True,
        'auto_execute': False,
    }


def evaluate(db, rows, *, limit=24, now=None):
    """只根据当前可见任务和 Runtime 证据生成建议。

    相同任务只产生一个主建议；解决、取消或权限失效的任务不会继续被催促。
    不调用模型，不读取 Companion 消息，不写入任何状态。
    """
    rows = [dict(row) if not isinstance(row, dict) else row for row in rows]
    visible = [row for row in rows if row['status'] not in _TERMINAL and row.get('permission_state') not in {'expired', 'revoked'}]
    suggestions = []
    handled = set()

    # 1. 当前明确需要用户处理的状态优先于其他观察。
    for row in visible:
        status = row['status']
        if status in _ATTENTION:
            kind = 'blocked' if status in {'blocked', 'awaiting_user'} else 'failure'
            label, reason = _ATTENTION[status]
            streak = _failure_streak(db, row['id']) if status in {'failed', 'interrupted'} else 0
            if streak >= 2:
                reason = f'最近连续 {streak} 次执行失败或中断，当前任务仍未形成可交付结果，建议先核对原因，不自动重试。'
            suggestions.append(_suggestion(kind, [row], reason=reason, label=label,
                                           priority='high' if status in {'blocked', 'awaiting_user'} else 'normal',
                                           evidence={'status': status, 'updated_at': row['updated_at'],
                                                     **({'failed_attempts': streak} if streak else {})}))
            handled.add(row['id'])

    # 2. 明确的交付冲突单独提示；不根据文件名猜测冲突。
    for row in visible:
        if row['id'] in handled:
            continue
        if _current_delivery_conflict(db, row['id']):
            suggestions.append(_suggestion('conflict', [row], reason='已记录文件或成果交付冲突，继续执行前应先核对保留版本。',
                                           label='成果冲突', priority='high', evidence={'task_id': row['id']}))
            handled.add(row['id'])

    # 3. 只有连续两次明确失败才提出“检查重复失败”，避免一次瞬时错误造成打扰。
    for row in visible:
        if row['id'] in handled:
            continue
        failures = _failure_streak(db, row['id'])
        if failures >= 2:
            suggestions.append(_suggestion('repeated_failure', [row],
                                           reason=f'已核实最近连续 {failures} 次失败或中断，建议先检查原因，不自动重试。',
                                           label='连续失败', priority='high',
                                           evidence={'failed_attempts': failures}))
            handled.add(row['id'])

    # 4. 同一工作目录内，目标投影高度相似且仍未完成时提示重复任务。
    # 这是观察，不是去重器：不自动合并、取消、重试或改变授权。
    candidates = [row for row in visible if row['id'] not in handled and _goal_key(row)]
    for group in _duplicate_groups(candidates):
        if len(group) < 2:
            continue
        suggestions.append(_suggestion('duplicate', group, reason='发现多个仍在处理且目标表述相近的任务，建议确认是否保留一个。',
                                       label='可能重复', evidence={'count': len(group)}))
        handled.update(row['id'] for row in group)

    # 5. 任务仍在处理且结果版本已变化时提示成果变化；已结束任务由正式交付通知负责。
    for row in visible:
        if row['id'] in handled or row['status'] not in _ACTIVE:
            continue
        try:
            version = int(row.get('result_revision') or 0)
        except (TypeError, ValueError):
            version = 0
        if version > 1 and row.get('artifact_watermark'):
            suggestions.append(_suggestion('result_changed', [row],
                                           reason=f'任务已有第 {version} 版结果变化，建议核对当前版本和补充要求。',
                                           label='成果有变化', evidence={'result_revision': version}))
            handled.add(row['id'])

    # 6. 可复用做法的证据通常来自已完成任务；它与当前异常建议使用不同的可见性。
    suggestions.extend(_practice_suggestions(db, rows, handled))

    # 7. 未完成项目只在有多个未完任务时提示，避免把单个正常任务误报为项目风险。
    projects = defaultdict(list)
    for row in visible:
        if row['id'] not in handled and row.get('directory'):
            projects[_text(row['directory'])].append(row)
    for project, group in projects.items():
        if len(group) >= 3:
            suggestions.append(_suggestion('unfinished_project', group,
                                           reason='同一工作目录仍有多个未完成任务，建议确认下一步优先级。',
                                           label='项目待收束', evidence={'directory': project, 'count': len(group)}))

    order = {'high': 0, 'normal': 1, 'low': 2}
    def freshness(item):
        values = [str(row.get('updated_at') or '') for row in rows if int(row['id']) in item['task_ids']]
        return max(values, default='')
    suggestions.sort(key=lambda item: item['id'])
    for item in suggestions:
        item['revision'] = _revision(item)
    current = _now(now)
    suggestions = [item for item in suggestions if not _controlled(db, item, current)]
    # A stale high-priority observation must not occupy the whole suggestion
    # budget forever. Fresh evidence is the primary navigation signal; urgency
    # breaks ties so a newly blocked item still precedes a newly normal item.
    suggestions.sort(key=lambda item: order.get(item['priority'], 9))
    suggestions.sort(key=freshness, reverse=True)
    return suggestions[:max(1, int(limit))]
