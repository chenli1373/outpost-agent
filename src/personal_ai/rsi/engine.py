"""从两层修订的原始记录生成只读快照。编号只在各自来源内有序。"""

import json

from ..domain.skill_repair import REPEATED_CANDIDATE, REPEATED_REGRESSION
from .interruption import budget_notice, interruption_notice
from .evaluations import evaluations
from .experiments import harness_progress
from .versions import version_state, version_notice

_LABELS = {
    'skill_candidate': '技能草稿', 'runtime_harness': '任务执行流程',
    'harness_review_format': '审核格式', 'harness_review_format_verification': '审核对照',
    'revision': '技能修订', 'package': '整套技能修订',
}


def progress(row):
    status, reason = row['status'], row['error']
    if reason == 'repeated_invalid_proposal' and not row['acknowledged']:
        return 'attention', '两次方案和失败原因相同，已停止重试并保留原版。请核对材料或补充新依据。'
    if row['kind'] == 'runtime_harness':
        result = harness_progress(status, json.loads(row['history']), row['acknowledged'])
        if result:
            return result
    if row['released'] or status == 'published':
        return 'published', '曾发布新版本。当前使用的版本请以实际设置为准。'
    if status == 'queued' and reason == 'foreground_pending':
        return 'active', '已保存进度，先处理你的任务，空闲后继续。'
    if status in ('queued', 'running'):
        return 'active', '正在排队，无需重复提交。' if status == 'queued' else '正在处理。'
    if status in ('no_change', 'no_change_required'):
        return 'unchanged', '检查后无需修改。'
    if status == 'failed' and reason == 'review_format_failure_not_reproduced':
        if row['outcome'] == 'no_change_needed':
            return 'unchanged', '审核符合预期，格式正常，无需修复。'
        if row['outcome'] == 'verdict_mismatch':
            return 'disputed', '格式正常，但判断与预期不一致，需要核对依据。'
        return 'unknown', '未复现格式问题，缺少判断是否符合预期的记录。'
    if status == 'needs_review':
        if row['acknowledged']:
            return 'seen', '复核提醒已读。'
        return 'attention', '请查看验证结果，再决定是否继续。'
    if status == 'prepared':
        return 'recorded', '已记录改进建议，还没有开始修订。当前做法未改变。'
    if status == 'planned':
        return 'attention', '方案已准备好，请核对验证材料和范围。'
    if status == 'reviewed':
        if row['outcome'] == 'clarify':
            return 'attention', '需要你补充要求，才能继续。'
        return 'attention', '审查已结束，请核对结果。尚未发布。'
    if status in ('revoked', 'superseded'):
        return 'stopped', '授权已撤回。' if status == 'revoked' else '已由新反馈接替。'
    if status in ('waiting', 'failed', 'interrupted'):
        if reason in (REPEATED_CANDIDATE, REPEATED_REGRESSION):
            return 'attention', reason
        if notice := budget_notice(reason):
            return 'blocked', notice
        if reason in ('service_interrupted', 'service_stopped') or status == 'interrupted':
            return 'blocked', '上次运行中断，继续前请先核对已执行的操作。'
        if reason == 'sample_required':
            return 'attention', '需要你提供可用于验证的样例。'
        if reason in ('authorization_changed', 'authorization_required_after_restore'):
            return 'blocked', '原授权已变化，请先核对允许的范围。'
        if status == 'waiting' and not row['acknowledged']:
            return 'attention', '已暂停，请核对上次结果后再继续。'
        return 'stopped', '本次未完成。'
    if status == 'succeeded' and row['kind'] == 'skill_candidate':
        return 'candidate', '技能草稿已生成。'
    if status == 'completed':
        return 'tested', '对照已完成，仍需核对效果。'
    return 'unknown', '现有记录不足以判断进度。'


_SOURCES = {
    'revision': '''SELECT id,'revision' kind,status,diagnostic error,acknowledged,
        NULL outcome,0 released FROM skill_auto_revisions''',
    'package': '''SELECT l.candidate id,'package' kind,coalesce(r.state,'prepared') status,r.error,0 acknowledged,
        json_extract(v.review,'$.verdict') outcome,p.candidate IS NOT NULL released
        FROM skill_package_revision_lineage l
        LEFT JOIN skill_package_revision_controls r ON r.candidate=l.candidate
        LEFT JOIN skill_package_candidate_reviews v ON v.candidate=r.candidate
        LEFT JOIN skill_package_releases p ON p.candidate=r.candidate
        WHERE l.superseded_by IS NULL''',
    'repair': '''SELECT id,kind,status,error,CASE WHEN kind='runtime_harness' AND json_valid(history) THEN history ELSE '[]' END history,
        acknowledged_at IS NOT NULL acknowledged,
        CASE WHEN error='review_format_failure_not_reproduced' AND json_valid(history)
        THEN json_extract(history,'$[0].outcome') END outcome,
        EXISTS(SELECT 1 FROM review_format_releases f WHERE f.repair_id=r.id) released
        FROM repair_runs r''',
}


def recorded_progress(db, row):
    if row['kind'] == 'package' and not row['released']:
        if notice := interruption_notice(db, row['id'], row['status'], row['error']):
            return 'blocked', notice
    return progress(row)


def package_notice(db, row, message):
    if row['released'] or row['status'] == 'reviewed':
        info = version_state(db, row['id'])
        if row['released'] or info['state'] == 'trial':
            return version_notice(info) + '。'
    return message


def feedback_progress(db, number):
    row = db.execute(_SOURCES['package'] + ' AND l.candidate=?', (number,)).fetchone()
    if row:
        return package_notice(db, row, recorded_progress(db, row)[1])
    if db.execute('SELECT 1 FROM skill_package_revision_lineage WHERE candidate=? AND superseded_by IS NOT NULL',
                  (number,)).fetchone():
        return '已由新反馈接替。'
    return '暂时无法核对这次修改的进度。'


def release_summary(db, project=None):
    from datetime import date
    from .weekly import _since

    _, since = _since(date.today(), 6)
    active = db.execute('''SELECT count(*) FROM skill_package_releases r
        JOIN installed_skill_bindings b ON b.project_digest=r.project_digest AND b.version=r.version
        WHERE r.created_at BETWEEN ? AND CURRENT_TIMESTAMP AND (? IS NULL OR r.project_digest=?)''', (since, project, project)).fetchone()[0]
    enabled = db.execute('SELECT count(*) FROM installed_skill_revision_policies WHERE enabled=1 AND (? IS NULL OR project_digest=?)',
                         (project, project)).fetchone()[0]
    return dict(active_recent=active, preauthorized=enabled)


def snapshot(store, *, pending=False, limit=8, project_key=None):
    from hashlib import sha256
    project = sha256(project_key.encode()).hexdigest() if project_key else None
    items = []
    total = running = queued = 0
    with store.session() as db:
        db.execute('BEGIN')
        for source, query in _SOURCES.items():
            shown = 0
            params = ()
            if project and source == 'package':
                query += " AND l.candidate IN (SELECT id FROM skill_package_candidates WHERE json_extract(inputs,'$.project_digest')=?)"
                params = (project,)
            elif project and source == 'revision':
                query += ' WHERE project=?'
                params = (project_key,)
            for row in db.execute(query + ' ORDER BY id DESC', params):
                state, message = recorded_progress(db, row)
                if pending and state != 'attention':
                    continue
                total += 1
                if state == 'active':
                    if row['status'] == 'queued':
                        queued += 1
                    else:
                        running += 1
                if shown < limit:
                    if source == 'package':
                        message = package_notice(db, row, message)
                    items.append({'id': f"{source}:{row['id']}", 'label': _LABELS.get(row['kind'], '流程检查'),
                                  'state': state, 'message': message})
                    shown += 1
        if not pending:
            count, results, validating, waiting = evaluations(db, store, limit, project=project)
            total += count
            items.extend(results)
            overview = dict(running=running, queued=queued + waiting, validating=validating, **release_summary(db, project))
            return dict(total=total, items=items, overview=overview)
    return dict(total=total, items=items)


def task_progress_text(db, task_id, query, *, displayed=None):
    """只返回指定任务的固定状态文案，避免暴露跨任务的反思、编号和统计。"""
    if query not in ('all', 'task', 'pending', 'version'):
        return '微信只显示当前任务的技能改进进度。项目经验和审核统计请在电脑上查看。'
    if task_id is None:
        return '请先切换到要查看的任务会话，再问“你最近优化了什么？”。说“有哪些会话”可以查看列表。'
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='skill_package_revision_controls'").fetchone():
        return '当前会话还没有可查看的技能改进记录。'
    rows = db.execute(_SOURCES['package'] + ''' AND l.candidate IN (
        SELECT id FROM skill_package_candidates WHERE json_extract(inputs,'$.origin.task_id')=?)
        ORDER BY l.candidate DESC''', (task_id,))
    messages = []
    for row in rows:
        state, message = recorded_progress(db, row)
        if query == 'pending' and state != 'attention':
            continue
        if row['status'] == 'reviewed' and not row['released'] and row['outcome'] == 'pass':
            message = '审查通过，尚未发布。请在电脑上核对效果。'
        if query == 'version':
            if row['released']:
                message = version_notice(version_state(db, row['id'])) + '。'
            else:
                message = '还没有生效。' + message
        if displayed is not None:
            displayed.append(row['id'])
        messages.append(message)
        if len(messages) == 5:
            break
    if not messages:
        return '当前会话没有等你确认的技能改进。' if query == 'pending' else '当前会话还没有可查看的技能改进记录。'
    return '当前会话的技能改进（最近在前）\n' + '\n'.join('• ' + message for message in messages)
