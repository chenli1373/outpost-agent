"""投影执行区间，暂停和审批只遮盖底层状态，不重置排队或依赖。"""
from collections import Counter
from datetime import datetime


PHASES = {'task_created': 'unknown', 'task_scheduled': 'queued', 'execution_waiting': 'queued',
          'execution_acquired': 'executing', 'task_started': 'executing', 'session_finished': 'idle'}
FLAGS = {'task_paused': ('paused', True), 'task_resumed': ('paused', False),
         'work_dependencies': ('dependency', True), 'work_dependencies_pinned': ('dependency', False),
         'approval_wait_started': ('approval', True), 'approval_wait_finished': ('approval', False)}
EVENTS = tuple(PHASES) + tuple(FLAGS)


def timeline(events, status, now):
    phase = 'unknown'
    flags = set()
    intervals = []
    for event in events:
        kind = event['type']
        at = datetime.fromisoformat(event['created_at'])
        if intervals and at < intervals[-1]['start']:
            return None  # 系统时钟回拨，不能可靠重建。
        if kind in FLAGS:
            flag, enabled = FLAGS[kind]
            (flags.add if enabled else flags.discard)(flag)
        elif kind in PHASES:
            phase = PHASES[kind]
            if kind == 'session_finished':
                flags.clear()
                if event['status'] in {'blocked', 'awaiting_user'}:
                    phase = 'waiting'
        current = next((name for name in ('paused', 'approval', 'dependency') if name in flags), phase)
        if not intervals or intervals[-1]['phase'] != current:
            intervals.append(dict(phase=current, start=at))
    if not intervals:
        return None
    active = status in {'running', 'paused', 'blocked', 'awaiting_user'}
    if active and now < intervals[-1]['start']:
        return None
    end = now if active else intervals[-1]['start']
    totals = Counter()
    segments = []
    for i, item in enumerate(intervals):
        stop = intervals[i+1]['start'] if i+1 < len(intervals) else end
        duration = (stop - item['start']).total_seconds()
        totals[item['phase']] += duration
        if duration or active:
            segments.append(dict(phase=item['phase'], start=item['start'].isoformat(), end=stop.isoformat()))
    return dict(as_of=now.isoformat(), phase=intervals[-1]['phase'] if active else 'finished',
                elapsed_seconds=(end-intervals[0]['start']).total_seconds(), seconds=dict(totals), segments=segments)
