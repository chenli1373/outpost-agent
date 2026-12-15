"""按执行记录统计工具阶段，重叠区间只计一次。"""
from datetime import datetime


def _duration(intervals):
    end = None
    total = 0.0
    for start, finish in sorted(intervals):
        if end is None or end < start:
            end = start
        if finish > end:
            total += (finish - end).total_seconds()
            end = finish
    return total


def timing_text(trace):
    calls = trace['model_calls']
    if not calls:
        return '当前任务还没有可核对的运行时间。'
    call = calls[-1]
    tools = [item for item in trace['tool_calls'] if item['model_call_id'] == call['id']]
    if not call.get('finished_at'):
        return '最近一轮还没有结束时间，暂时无法判断耗时。'
    start, end = map(datetime.fromisoformat, (call['started_at'], call['finished_at']))
    if end < start:
        return '运行时间记录异常，暂时无法比较。'
    lines = [f"最近一轮运行了 {(end-start).total_seconds():.2f} 秒，包含 {len(tools)} 次工具请求。"]
    if tools:
        checks, executions = [], []
        for tool in tools:
            if not all(tool.get(k) for k in ('review_started_at', 'created_at', 'finished_at')):
                continue
            begin, dispatch, finish = map(datetime.fromisoformat, (tool['review_started_at'], tool['created_at'], tool['finished_at']))
            if start <= begin <= dispatch <= finish <= end:
                checks.append((begin, dispatch))
                executions.append((dispatch, finish))
        if checks:
            duration = _duration(checks + executions)
            lines.append(f'其中工具环节覆盖 {duration:.2f} 秒。检查和等待确认合计 {_duration(checks):.2f} 秒，'
                         f'后续处理 {_duration(executions):.2f} 秒。并行时段可能重叠。')
        if len(checks) != len(tools):
            lines.append(f'{len(tools)-len(checks)} 次工具请求的时间记录不完整，未计入分项。')
    retries = sum(event['model_call_id'] == call['id'] for event in trace['provider_retry_events'])
    if retries:
        lines.append(f'这一轮还发生了 {retries} 次模型请求重试。')
    return '\n'.join(lines)
