"""User-facing health derived from supervisor state and committed business receipts."""
from datetime import datetime, timezone
import json
import sqlite3
import time

from ..application.background_tasks import BackgroundSupervisor


_LABELS = {'scheduler': '任务派发', 'calendar': '定时任务', 'companion': '主动聊天',
           'memory': '记忆整理', 'memory-maintenance': '记忆维护', 'backup': '本机备份',
           'work-observer': '工作观察', 'desktop-notices': '桌面通知', 'system-maintenance': '系统维护',
           'wechat-poll': '微信接收', 'wechat-dispatch': '微信发送', 'wechat-documents': '微信文件处理'}


def _backup_time(raw):
    try:
        stamp = datetime.fromisoformat(json.loads(raw)['created_at'])
        return stamp.astimezone(timezone.utc).timestamp() if stamp.tzinfo else None
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


def business_receipts(store, now):
    """Read only counters and timestamps. Waiting for approval/backoff isn't overdue."""
    result = {}
    with store.session() as db:
        db.execute('BEGIN')
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        if 'runtime_input_queue' in tables:
            result['scheduler'] = dict(db.execute("""SELECT
                (SELECT count(*) FROM runtime_input_queue WHERE status='queued') AS queued,
                (SELECT unixepoch(created_at) FROM runtime_events WHERE type='session_finished'
                    AND json_extract(detail,'$.status')='completed' ORDER BY id DESC LIMIT 1) AS success_at,
                (SELECT unixepoch(created_at) FROM runtime_events WHERE type='session_finished'
                    AND json_extract(detail,'$.status')='failed' ORDER BY id DESC LIMIT 1) AS failure_at""").fetchone())
        if 'calendar_runs' in tables:
            result['calendar'] = dict(db.execute("""SELECT
                (SELECT count(*) FROM calendar_runs r JOIN calendar_plans p ON p.id=r.plan_id
                    WHERE p.state='active' AND r.status='pending') AS queued,
                (SELECT count(*) FROM calendar_plans WHERE state='active' AND due<?1) +
                (SELECT count(*) FROM calendar_runs r JOIN calendar_plans p ON p.id=r.plan_id
                    WHERE p.state='active' AND r.status='pending' AND r.due<?1
                    AND coalesce(r.next_retry_at,0)<?1 AND coalesce(r.reason,'') NOT LIKE 'waiting_for_%') AS overdue,
                max(finished) FILTER(WHERE status IN ('completed','reminded')) AS success_at,
                max(finished) FILTER(WHERE status IN ('failed','missed')) AS failure_at FROM calendar_runs""",
                (now-60,)).fetchone())
        if 'desktop_outbox' in tables:
            result['desktop-notices'] = dict(db.execute("""SELECT count(*) AS queued,
                count(*) FILTER(WHERE next_at<? AND expires>?) AS overdue FROM desktop_outbox
                WHERE next_at IS NOT NULL""", (now-60, now)).fetchone())
        if 'main_dream_versions' in tables:
            result['memory'] = dict(db.execute("""SELECT max(unixepoch(created)) AS success_at,
                (SELECT count(*) FROM main_dream_queue WHERE status IN ('pending','requested')) AS queued
                FROM main_dream_versions""").fetchone())
        if 'main_conversation_generations' in tables:
            result['companion'] = dict(db.execute("""SELECT max(unixepoch(m.created_at)) AS success_at
                FROM main_conversation_generations g JOIN main_conversation_messages m ON m.id=g.message_id
                WHERE g.source='proactive' AND g.status='completed'""").fetchone())
        settings = dict(db.execute("""SELECT key,value FROM settings
            WHERE key IN ('automatic_backup','last_backup','last_backup_failure')"""))
        success = _backup_time(settings.get('last_backup'))
        failure = _backup_time(settings.get('last_backup_failure'))
        result['backup'] = dict(success_at=success, failure_at=failure,
                                failed=settings.get('automatic_backup')=='on' and bool(failure and failure>(success or 0)))
    return result


def _issue(name, status, message, suggestion, *, manual=False):
    return dict(name=name, status=status, title=_LABELS.get(name, '后台服务'), message=message,
                suggestion=suggestion, requires_action=manual)


def report(workers, business, storage):
    issues = []
    for row in workers:
        name, status = row['name'], row['status']
        metrics = row['business'] = dict(business.get(name, {}))
        if row.get('last_success_at'):
            metrics['success_at'] = max(row['last_success_at'], metrics.get('success_at') or 0)
        if status in BackgroundSupervisor.ATTENTION:
            retry = row.get('retry_in')
            if retry is not None:
                issue = _issue(name, status, '暂时中断，正在自动恢复。', f'约 {max(1, round(retry))} 秒后重试，无需重复提交。')
            elif status in {'isolated', 'cancelling', 'probing'}:
                issue = _issue(name, status, '正在核对上次运行，暂不启动重复实例。', '请稍候，暂时无需操作。')
            else:
                issue = _issue(name, status, '已暂停，相关工作不会自动推进。', '检查配置与权限后再恢复服务。', manual=True)
            issues.append(issue)
        elif status in BackgroundSupervisor.ACTIVE and metrics.get('overdue'):
            issues.append(_issue(name, 'overdue', f"有 {metrics['overdue']} 项已到期但尚未处理。", '后台会继续检查，无需重复提交。'))
        elif status in BackgroundSupervisor.ACTIVE and (metrics.get('failed') or row.get('business_failed')):
            issues.append(_issue(name, 'failed', '上次处理未完成。', '后台将再次检查，请先保留原始数据。'))
    if business.get('unavailable'):
        issues.append(_issue('receipts', 'unknown', '暂时无法核对业务结果。', '请稍后刷新，不要重复提交。'))
    if storage in {'maintenance', 'danger'}:
        issues.append(dict(_issue('storage', storage, '磁盘空间不足，已延后非必要工作。' if storage=='danger'
            else '剩余空间不足以安全备份。', '请腾出磁盘空间，后台会自动复查。', manual=True), title='本机存储'))
    starting = any(w['status'] in {'registered','starting'} for w in workers)
    return dict(alive=True, workers=workers, storage=storage, issues=issues,
                attention=[w for w in workers if w['status'] in BackgroundSupervisor.ATTENTION],
                summary='部分后台能力需要核对' if issues else ('正在启动' if starting else '正常'))


def read_business(store):
    try:
        return business_receipts(store, time.time())
    except sqlite3.Error:
        return {'unavailable': True}
