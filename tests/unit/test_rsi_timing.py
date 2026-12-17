from personal_ai.rsi.timing import timing_text
from personal_ai.rsi.queries import timing_query


def test_union_of_intervals():
    def stamp(i): return '2026-01-01T00:00:%02d+00:00'%i
    tools = [{'model_call_id':1,'review_started_at':stamp(a),'created_at':stamp(b),'finished_at':stamp(c)} for a,b,c in [(1,2,5),(3,4,6)]]
    trace = {'model_calls':[{'id':1,'started_at':stamp(0),'finished_at':stamp(7)}], 'tool_calls':tools,'provider_retry_events':[]}
    result=timing_text(trace)
    assert '5.00 秒' in result and '2.00 秒' in result and '4.00 秒' in result
    del tools[0]['review_started_at']
    assert '1 次工具请求的时间记录不完整' in timing_text(trace)
    assert timing_query('刚才太慢了，看看哪里费时间。')
    assert not timing_query('帮我分析程序为什么这么慢')
