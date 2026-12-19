from contextlib import nullcontext
from os import terminal_size

import pytest
from rich.cells import cell_len

from personal_ai.interfaces.cli.status_panel import _draw, show_status_panel, _state_style
from personal_ai.interfaces.cli.terminal import Composer


def test_status_values_use_semantic_colors():
    assert _state_style('已完成') == 'cli.status.success'
    assert _state_style('运行中 · 第 2 步') == 'cli.status.active'
    assert _state_style('等待用户确认') == 'cli.status.waiting'
    assert _state_style('结果待核实') == 'cli.status.waiting'
    assert _state_style('失败 · 网络不可用') == 'cli.status.failure'
    assert _state_style('文件大小 2 MB') == 'dim'


def test_panel_keeps_tab_state_and_opens_selected_task(monkeypatch):
    composer = Composer()
    composer.reset('保留草稿')
    size = terminal_size((90, 24))
    pages = []
    frames = []
    keys = iter(('right', 'right', 'right', 'down', 'right', 'left', 'paste_start',
                 'enter', 'paste_end', 'enter'))
    monkeypatch.setattr(composer, 'active', nullcontext)
    monkeypatch.setattr(composer, 'size', lambda: size)
    monkeypatch.setattr(composer, 'key', lambda _: next(keys))
    monkeypatch.setattr(composer, 'draw_bottom', lambda _, lines: frames.append(lines))

    def load(tab):
        pages.append(tab)
        if tab == 3:
            return [(None, '需要处理', None), (4, '#4 第一项', ''), (9, '#9 第二项', '')]
        return [(None, '字段', '数据\x1b')]

    assert show_status_panel(composer, load) == 9
    assert pages == [0, 1, 2, 3, 4]
    assert composer.snapshot() == '保留草稿'
    assert not composer.pasting
    tab_line = frames[-1][3]
    assert [tab_line.plain[span.start:span.end].strip() for span in tab_line.spans
            if span.style == 'cli.report.tab'] == ['Tasks']
    assert any('› #9' in line.plain for line in frames[-1])
    assert all(line.cell_len == 89 and '\x1b' not in line.plain for frame in frames for line in frame)


def test_panel_handles_short_window_and_escape(monkeypatch):
    composer = Composer()
    frames = []
    size = terminal_size((25, 6))
    monkeypatch.setattr(composer, 'active', nullcontext)
    monkeypatch.setattr(composer, 'size', lambda: size)
    monkeypatch.setattr(composer, 'key', lambda _: 'escape')
    monkeypatch.setattr(composer, 'draw_bottom', lambda _, lines: frames.append(lines))
    assert show_status_panel(composer, lambda _: [(None, '暂无后台任务', None)], start=3) is None
    assert len(frames[0]) <= size.lines
    assert any('Tasks' in line.plain for line in frames[0])


@pytest.mark.parametrize(('background', 'surface', 'tab_fill'), [
    ((30, 30, 30), '#393939', '#4c4c4c'),
    ((255, 255, 255), '#f4f4f4', '#dcdcdc'),
])
def test_report_matches_upstream_layout_and_keeps_values_aligned(monkeypatch, background, surface, tab_fill):
    composer = Composer()
    composer.background = background
    frames = []
    monkeypatch.setattr(composer, 'draw_bottom', lambda _, lines: frames.append(lines))
    rows = [(None, '模型', 'DeepSeek'), (None, '工作目录', '/project/' + 'nested/' * 15 + 'end')]
    width, height = 71, 24
    _draw(composer, terminal_size((width, height)), 0, {0: rows}, 0, None, '0.1.0')
    frame = frames[0]
    assert frame[0].plain == ' ' * (width - 1)
    assert frame[1].plain[:19] == '  >_ Session status'
    assert frame[1].plain.endswith('v0.1.0  ')
    assert frame[3].plain.startswith('   Overview   Configuration   Session   Tasks ')
    model, directory, continuation = [line.plain for line in frame[5:8]]
    value_col = cell_len(model[:model.index('DeepSeek')])
    assert cell_len(directory[:directory.index('/project/')]) == value_col
    assert len(continuation) - len(continuation.lstrip()) == value_col
    assert any('end' in line.plain for line in frame)
    assert any(span.style == 'bold' for span in frame[1].spans)
    assert any(span.style == 'dim' for span in frame[5].spans)
    assert any(span.style == 'cli.report.key' for span in frame[-2].spans)
    console, _, _ = composer.transcript_console(width)
    assert frame[0].style.bgcolor.name == surface
    assert console.get_style('cli.report.tab').bgcolor.name == tab_fill


def test_storage_tab_from_overview(monkeypatch):
    from personal_ai.interfaces.cli.status_panel import STORAGE_TAB
    from personal_ai.interfaces.cli.memory import storage_fields
    composer = Composer()
    frames = []
    keys = iter(('right', 'right', 'right', 'right', 'right', 'escape'))
    monkeypatch.setattr(composer,'active',nullcontext)
    monkeypatch.setattr(composer,'size',lambda:terminal_size((86,24)))
    monkeypatch.setattr(composer,'key',lambda _:next(keys))
    monkeypatch.setattr(composer,'draw_bottom',lambda _,lines:frames.append(lines))
    def load(tab):
        if tab != STORAGE_TAB:
            return [(None,'首页',None)]
        return [(None,label,value) for label,value in storage_fields(dict(status='readable',size_bytes=12345,free_bytes=5000000000))]
    show_status_panel(composer,load)
    frame=''.join(row.plain for row in frames[-1])
    assert 'Storage' in frame and '磁盘可用' in frame and '暂无成功记录' in frame


def test_activity_tab_is_available_without_a_parallel_store(monkeypatch):
    from personal_ai.interfaces.cli.status_panel import ACTIVITY_TAB
    composer = Composer()
    frames = []
    keys = iter(('right',) * ACTIVITY_TAB + ('escape',))
    monkeypatch.setattr(composer, 'active', nullcontext)
    monkeypatch.setattr(composer, 'size', lambda: terminal_size((90, 24)))
    monkeypatch.setattr(composer, 'key', lambda _: next(keys))
    monkeypatch.setattr(composer, 'draw_bottom', lambda _, lines: frames.append(lines))
    def load(tab):
        return [(None, '当前工作', '处理中')] if tab == ACTIVITY_TAB else [(None, '首页', None)]
    show_status_panel(composer, load)
    frame = ''.join(row.plain for row in frames[-1])
    assert 'Activity' in frame and '当前工作' in frame and '处理中' in frame


def test_rsi_panel_keeps_selection_after_detail(monkeypatch):
    from personal_ai.interfaces.cli.rsi import show_rsi_panel
    composer = Composer()
    frames = []
    keys = iter(('right', 'down', 'enter', 'escape', 'right', 'right', 'escape'))
    monkeypatch.setattr(composer, 'active', nullcontext)
    monkeypatch.setattr(composer, 'size', lambda: terminal_size((54, 20)))
    monkeypatch.setattr(composer, 'key', lambda _: next(keys))
    monkeypatch.setattr(composer, 'draw_bottom', lambda _, lines: frames.append('\n'.join(line.plain for line in lines)))
    def api(path):
        if path == '/skill-library/revisions/2':
            return {'id':2,'status':'reviewed','review':{'verdict':'pass'}}
        if path == '/rsi/quality':
            return {}
        return {'total':2,'items':[{'id':f'package:{i}','label':'技能','message':'请核对'} for i in (1,2)]}
    assert show_rsi_panel(composer, api)==['2']
    assert '独立审查通过' in frames[3] and '返回' in frames[3]
    assert '› 技能 #2' in frames[4] and '本机全部' in frames[-1]
