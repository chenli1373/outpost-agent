from personal_ai.runtime.report_search import indexed_view, passages
from personal_ai.skills.scheduled.weekly_reader import weekly_reader
from personal_ai.skills.scheduled.profiles import weekly_sections
from personal_ai.application.calendar_tasks import CalendarTasks


def test_index_selection():
    url='https://example.org/a'
    page='Published 10 December 2026. ' + 'This is a new development. '*8
    assert '[2]' in indexed_view('web_fetch',page,{'body_spans':[[url,0,len(page)]]})
    item=dict(kind='brief',url=url,source_type='primary',date='2026-12-10',markdown='### 消息')
    def selected(refs,pages):
        return '### 消息' in weekly_sections(dict(first='2026-12-07',end='2026-12-14'),[item|dict(refs=refs)],{url:pages},CalendarTasks._ai_module)[1]
    assert selected([1,2],[page])
    for refs in ([1,200],[True,2],[2,3],[1,1],['1',2]):
        assert not selected(refs,[page])
    assert not selected([1,2],[page,page.replace('new','old')])


def test_reader(tmp_path):
    body='# 本期\n\n## 精讲\n\n### 看懂 <script>\n\n输入 → <script> → 输出\n\n[原文](https://example.org/a)'
    CalendarTasks._save_report(tmp_path, body, '周报', layout=weekly_reader)
    html=(tmp_path/'report.html').read_text()
    assert '<script>' not in html and 'class="flow"' in html
    assert 'href="#article-1"' in html and 'id="article-1"' in html
    assert 'default-src' in html and (tmp_path/'report.md').read_text()==body
