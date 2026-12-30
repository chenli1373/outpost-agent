"""从已核实的 Runtime 状态推导 Main 工作建议。

这里不派发、不修改任务，也不把建议写成消息；只把已有任务和事件压缩成
可解释、可去重的观察结果，供总会话和工作台展示。Companion 不会读取这份投影。
"""
from collections import defaultdict
import re


_ATTENTION = {
    'blocked': ('受阻', '任务当前受阻，需要你处理阻塞原因或补充信息。'),
    'awaiting_user': ('等待你处理', '任务在等待你的补充、选择或授权。'),
    'failed': ('执行失败', '任务最近一次执行失败，建议先核对失败原因和已有产物。'),
    'interrupted': ('已中断', '任务执行被中断，建议确认已有结果后再决定是否继续。'),
}
_ACTIVE = {'pending', 'running', 'paused', 'blocked', 'awaiting_user', 'failed', 'interrupted'}
_TERMINAL = {'completed', 'succeeded', 'cancelled'}


def _text(value):
    return re.sub(r'\s+', ' ', str(value or '')).strip()


def _key(value):
    return re.sub(r'[^\w\u4e00-\u9fff]+', '', _text(value).casefold())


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


def evaluate(db, rows, *, limit=24):
    """只根据当前可见任务和 Runtime 证据生成建议。

    相同任务只产生一个主建议；解决、取消或权限失效的任务不会继续被催促。
    不调用模型，不读取 Companion 消息，不写入任何状态。
    """
    rows = [dict(row) if not isinstance(row, dict) else row for row in rows]
    visible = [row for row in rows if row['status'] not in _TERMINAL and row.get('permission_state') not in {'expired'}]
    suggestions = []
    handled = set()

    # 1. 当前明确需要用户处理的状态优先于其他观察。
    for row in visible:
        status = row['status']
        if status in _ATTENTION:
            kind = 'blocked' if status in {'blocked', 'awaiting_user'} else 'failure'
            label, reason = _ATTENTION[status]
            suggestions.append(_suggestion(kind, [row], reason=reason, label=label,
                                           priority='high' if status in {'blocked', 'awaiting_user'} else 'normal',
                                           evidence={'status': status, 'updated_at': row['updated_at']}))
            handled.add(row['id'])

    # 2. 明确的交付冲突单独提示；不根据文件名猜测冲突。
    for row in visible:
        if row['id'] in handled:
            continue
        conflict = db.execute("""SELECT 1 FROM runtime_delivery_attempts
            WHERE task_id=? AND status='conflict' LIMIT 1""", (row['id'],)).fetchone()
        if conflict:
            suggestions.append(_suggestion('conflict', [row], reason='已记录文件或成果交付冲突，继续执行前应先核对保留版本。',
                                           label='成果冲突', priority='high', evidence={'task_id': row['id']}))
            handled.add(row['id'])

    # 3. 只有连续两次明确失败才提出“检查重复失败”，避免一次瞬时错误造成打扰。
    for row in visible:
        if row['id'] in handled:
            continue
        failures = db.execute("""SELECT count(*) FROM runtime_events
            WHERE task_id=? AND type='session_finished'
              AND json_extract(detail,'$.status') IN ('failed','interrupted','output_limit','context_limit')""",
                              (row['id'],)).fetchone()[0]
        if failures >= 2:
            suggestions.append(_suggestion('repeated_failure', [row],
                                           reason=f'已核实有 {failures} 次失败或中断记录，建议先检查原因，不自动重试。',
                                           label='连续失败', priority='high',
                                           evidence={'failed_attempts': failures}))
            handled.add(row['id'])

    # 4. 只在标题/摘要完全归一化相同且仍未完成时提示重复任务，不用模糊相似度猜测。
    grouped = defaultdict(list)
    for row in visible:
        if row['id'] not in handled:
            key = _key(row['title'] or row['summary'])
            if key:
                grouped[key].append(row)
    for group in grouped.values():
        if len(group) < 2:
            continue
        suggestions.append(_suggestion('duplicate', group, reason='发现多个仍在处理且目标表述相同的任务，建议确认是否保留一个。',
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

    # 6. 未完成项目只在有多个未完任务时提示，避免把单个正常任务误报为项目风险。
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
    # 同一优先级下优先展示最近变化的事项，避免旧验收任务长期占据建议位。
    suggestions.sort(key=lambda item: item['id'])
    suggestions.sort(key=freshness, reverse=True)
    suggestions.sort(key=lambda item: order.get(item['priority'], 9))
    return suggestions[:max(1, int(limit))]
