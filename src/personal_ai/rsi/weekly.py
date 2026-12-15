"""本机按反馈发生时间归组。不同项目、技能版本和规则独立统计。"""
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256


def record_feedback(db, number, project, version, rules, feedback):
    signature = sha256(feedback.strip().encode()).hexdigest()
    db.execute('''INSERT INTO rsi_feedback_events(candidate,project,version,rules,signature)
                  VALUES (?,?,?,?,?)''', (number,project,version,rules,signature))


def project_week(store, project_key, *, period='week', today=None):
    today = today or date.today()
    start = today - timedelta(days=today.weekday() if period == 'week' else 6)
    since = datetime.combine(start, datetime.min.time()).astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    project = sha256(project_key.encode()).hexdigest()
    with store.session() as db:
        db.execute('BEGIN')
        rows = db.execute('''SELECT count(*) occurrences, max(e.candidate) latest,
            count(DISTINCT json_extract(c.inputs,'$.origin.task_id')) tasks
            FROM rsi_feedback_events e JOIN skill_package_candidates c ON c.id=e.candidate
            WHERE e.project=? AND e.created_at BETWEEN ? AND CURRENT_TIMESTAMP
            GROUP BY e.version,e.rules,e.signature ORDER BY tasks DESC, occurrences DESC, latest DESC''',
            (project,since)).fetchall()
        repeated = [dict(row) for row in rows if row['tasks'] > 1]
        for item in repeated[:5]:
            item['feedback'] = db.execute("""SELECT substr(json_extract(inputs,'$.feedback_history[#-1]'),1,120)
                FROM skill_package_candidates WHERE id=?""", (item['latest'],)).fetchone()[0]
        releases = db.execute('''SELECT count(*) FROM skill_package_releases WHERE project_digest=?
            AND created_at BETWEEN ? AND CURRENT_TIMESTAMP''', (project,since)).fetchone()[0]
        return dict(start=start.isoformat(), total=sum(r['occurrences'] for r in rows), groups=len(rows),
                    repeats=len(repeated), items=repeated[:5], releases=releases)


def weekly_text(report):
    lines = [f"本项目自 {report['start']} 起的技能改进",
             f"记录了 {report['total']} 条反馈，归为 {report['groups']} 组。发布了 {report['releases']} 个版本。"]
    if report['repeats']:
        lines.append(f"有 {report['repeats']} 组反馈在不同任务中重复出现。")
        for item in report['items']:
            text = ' '.join((item['feedback'] or '').split())
            lines.append(f"  {item['tasks']} 个任务 · {text}（技能修订 #{item['latest']}）")
        lines.append(f"想看处理进度，可以说“查看技能修订{report['items'][0]['latest']}”。")
    else:
        lines.append('暂未发现跨任务重复的相同反馈。')
    lines.append('只统计有时间记录的反馈。同一技能版本和验收规则下，按相同原文归组。')
    return '\n'.join(lines)
