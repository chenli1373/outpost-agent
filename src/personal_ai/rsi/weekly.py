"""本机按反馈发生时间归组。不同项目、技能版本和规则独立统计。"""
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json

from .engine import feedback_progress


def record_feedback(db, number, project, version, rules, feedback):
    signature = sha256(feedback.strip().encode()).hexdigest()
    db.execute('''INSERT INTO rsi_feedback_events(candidate,project,version,rules,signature)
                  VALUES (?,?,?,?,?)''', (number,project,version,rules,signature))


def _since(today, days):
    start = today - timedelta(days=days)
    return start.isoformat(), datetime.combine(start, datetime.min.time()).astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def _summary(db, project, since, until):
    rows = db.execute('''SELECT count(*) occurrences, max(e.candidate) latest,
        count(DISTINCT json_extract(c.inputs,'$.origin.task_id')) tasks
        FROM rsi_feedback_events e JOIN skill_package_candidates c ON c.id=e.candidate
        WHERE e.project=? AND e.created_at BETWEEN ? AND CURRENT_TIMESTAMP AND e.created_at < ?
        GROUP BY e.version,e.rules,e.signature ORDER BY tasks DESC, occurrences DESC, latest DESC''',
        (project,since,until)).fetchall()
    repeated = [dict(row) for row in rows if row['tasks'] > 1]
    return dict(total=sum(r['occurrences'] for r in rows), groups=len(rows), repeats=len(repeated), items=repeated[:5])


def prepare_week(store):
    """每次空闲最多整理一个项目。缓存只有计数和编号，不保存反馈正文。"""
    today = date.today()
    _, since = _since(today, today.weekday())
    with store.session() as db:
        db.execute('BEGIN')
        event = db.execute('''SELECT e.project, max(e.candidate) latest, count(*) total
            FROM rsi_feedback_events e LEFT JOIN rsi_weekly_cache w ON w.project=e.project
            WHERE e.created_at BETWEEN ? AND CURRENT_TIMESTAMP
            GROUP BY e.project HAVING w.since IS NULL OR w.since<>? OR w.latest<>max(e.candidate)
                OR w.total<>count(*) ORDER BY latest LIMIT 1''', (since,since)).fetchone()
        if not event:
            return False
        result = _summary(db, event['project'], since, _since(today, -1)[1])
        db.execute('''INSERT OR REPLACE INTO rsi_weekly_cache(project,since,latest,total,summary)
            VALUES(?,?,?,?,?)''', (event['project'], since, event['latest'], event['total'], json.dumps(result)))
        return True


def project_week(store, project_key, *, period='week', today=None):
    today = today or date.today()
    end = today - timedelta(days=today.weekday() + 1) if period == 'previous' else today
    start, since = _since(end, end.weekday() if period == 'week' else 6)
    _, until = _since(end, -1)
    project = sha256(project_key.encode()).hexdigest()
    with store.session() as db:
        db.execute('BEGIN')
        cached = db.execute('''SELECT summary FROM rsi_weekly_cache WHERE project=? AND since=?
            AND (latest,total)=(SELECT max(candidate),count(*) FROM rsi_feedback_events
                WHERE project=? AND created_at BETWEEN ? AND CURRENT_TIMESTAMP AND created_at < ?)''',
            (project,since,project,since,until)).fetchone()
        result = json.loads(cached[0]) if cached else _summary(db,project,since,until)
        for item in result['items']:
            source = db.execute("""SELECT substr(json_extract(inputs,'$.feedback_history[#-1]'),1,120)
                FROM skill_package_candidates WHERE id=? AND json_extract(inputs,'$.project_digest')=?""", (item['latest'],project)).fetchone()
            item['feedback'] = source[0] if source else None
            if source:
                item['progress'] = feedback_progress(db, item['latest'])
        releases = db.execute('''SELECT count(*) FROM skill_package_releases WHERE project_digest=?
            AND created_at BETWEEN ? AND CURRENT_TIMESTAMP AND created_at < ?''', (project,since,until)).fetchone()[0]
        return dict(start=start, end=end.isoformat(), releases=releases, **result)


def weekly_text(report):
    lines = [f"本项目 {report['start']} 至 {report['end']} 的技能改进",
             f"记录了 {report['total']} 条反馈，归为 {report['groups']} 组。发布了 {report['releases']} 个版本。"]
    if report['repeats']:
        lines.append(f"有 {report['repeats']} 组反馈在不同任务中重复出现。")
        for index, item in enumerate(report['items'], 1):
            text = ' '.join((item['feedback'] or '').split())
            lines.append(f"  {index}. {item['tasks']} 个任务 · {text}（技能修订 #{item['latest']}）")
            if item.get('progress'):
                lines.append('    最近一次反馈的当前进度 · ' + item['progress'])
        lines.append('想看详情，可以说“看看第一条”或“进度怎么样了”。')
    else:
        lines.append('暂未发现跨任务重复的相同反馈。')
    lines.append('只统计有时间记录的反馈。同一技能版本和验收规则下，按相同原文归组。')
    return '\n'.join(lines)
