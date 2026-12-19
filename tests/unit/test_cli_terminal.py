from io import StringIO
from contextlib import nullcontext
import os
import re
import pty
from threading import Thread

import pytest

from rich.cells import chop_cells

from personal_ai.interfaces.cli import terminal


def test_clipboard_shortcuts_use_separate_image_and_text_paths(monkeypatch):
    composer = terminal.Composer()
    composer.reset()
    monkeypatch.setattr(terminal, '_clipboard_image', lambda: None)
    monkeypatch.setattr(terminal, '_clipboard_image_uri', lambda: None)
    assert composer.paste_clipboard(image=True) is False
    assert 'Ctrl+Shift+V' in composer.input_notice
    monkeypatch.setattr(terminal, '_clipboard_text', lambda: '粘贴文字')
    assert composer.paste_clipboard(image=False) is True
    assert composer.text == '粘贴文字'


def test_clipboard_image_marker_is_separate_from_prompt_text(monkeypatch, tmp_path):
    composer = terminal.Composer()
    composer.reset('请分析 ')
    image = tmp_path / 'pasted.png'
    image.write_bytes(b'\x89PNG\r\n')
    monkeypatch.setattr(terminal, '_clipboard_image', lambda: image)
    assert composer.paste_clipboard(image=True) is True
    assert composer.text == '请分析 '
    draft, cursor = composer.display_draft()
    assert draft.plain == '请分析 [Image #1] '
    assert cursor == len(draft.plain)
    assert len(composer.pasted_images) == 1
    assert composer.pasted_images[0].read_bytes() == image.read_bytes()


@pytest.mark.parametrize(('payload', 'expected'), [
    (b'\x16', 'paste_image'),
    (b'\x14', 'paste_text'), (b'\x1b[118;70:1u', 'paste_text'), (b'\x1b[118;5:1u', 'paste_image'),
    (b'\x1b[3~', 'delete'),
    (b'\x1b[86;6u', 'paste_text'),
    (b'\x1b[118;6u', 'paste_text'),
    (b'\x1b[27;6;86~', 'paste_text'),
    (b'\x1b[86;5u', 'paste_image'),
    (b'\x1b[27;5;86~', 'paste_image'),
])
def test_clipboard_key_sequences_are_distinct(monkeypatch, payload, expected):
    composer = terminal.Composer()
    monkeypatch.setattr(terminal.Composer, 'available', True)
    composer.waiting = payload
    monkeypatch.setattr(terminal.sys, 'stdin', type('Input', (), {'fileno': lambda self: 0})())
    monkeypatch.setattr(terminal.select, 'select', lambda *_: ([0], [], []))
    monkeypatch.setattr(terminal.os, 'read', lambda *_: b'')
    assert composer.key(0) == expected



@pytest.mark.parametrize('native_paste', [False, True])
@pytest.mark.parametrize('prompt', ['', '请分析截图'])
def test_image_paste_redraws_with_sequential_numbers_and_text_paste_cannot_add_image(
        monkeypatch, tmp_path, capsys, native_paste, prompt):
    image = tmp_path / 'clipboard.png'
    image.write_bytes(b'first image')
    second_image = tmp_path / 'clipboard-2.png'
    second_image.write_bytes(b'second image')
    clipboard_image = image
    master, slave = pty.openpty()
    with os.fdopen(master, 'rb', buffering=0) as output, os.fdopen(slave, 'rb', buffering=0) as keyboard:
        monkeypatch.setattr(terminal.sys, 'stdin', keyboard)
        monkeypatch.setattr(terminal.Composer, 'available', True)
        monkeypatch.setattr(terminal.Composer, 'size', staticmethod(lambda: os.terminal_size((100, 25))))
        monkeypatch.setattr(terminal, '_clipboard_image', lambda: clipboard_image)
        monkeypatch.setattr(terminal, '_clipboard_text', image.as_uri)
        composer = terminal.Composer()
        composer.status = 'Ready'
        composer.palette_checked = True
        render, read_key = composer.render, composer.key
        stage = 0

        def render_and_type(label):
            nonlocal stage, clipboard_image
            render(label)
            if composer.pasting:
                return
            frame = capsys.readouterr().out
            if stage == 0:
                assert '[Image #1]' not in frame
                os.write(output.fileno(), b'\x16')
            elif stage == 1:
                assert '[Image #1]' in frame
                assert '\x1b[J' not in frame and 'Ready' not in frame
                assert composer.pasted_images == [image]
                uri = image.as_uri().encode()
                paste = b'\x1b[200~' + uri + b'\x1b[201~' if native_paste else b'\x1b[118;6u'
                os.write(output.fileno(), paste)
            elif stage == 2:
                assert '[Image #2]' not in frame and '\x1b[J' not in frame
                assert '粘贴图片请使用 Ctrl+V' in frame
                assert composer.pasted_images == [image] and not composer.text
                clipboard_image = second_image
                os.write(output.fileno(), b'\x16')
            elif stage == 3:
                assert '[Image #1] [Image #2]' in frame
                assert composer.pasted_images == [image, second_image]
                os.write(output.fileno(), prompt.encode() if prompt else b'\r')
            elif composer.text == prompt:
                assert '[Image #1] [Image #2] ' + prompt in frame
                os.write(output.fileno(), b'\r')
            stage += 1

        def key_with_deadline(_):
            key = read_key(0.5)
            assert key is not None, '输入框没有重画，无法触发下一次按键'
            return key

        monkeypatch.setattr(composer, 'render', render_and_type)
        monkeypatch.setattr(composer, 'key', key_with_deadline)
        assert composer.read_prompt('› ', '', lambda _: []) == prompt
        sent = capsys.readouterr().out
        assert ('[Image #1] [Image #2] ' + prompt).rstrip() in sent
        assert composer.pasted_images == [image, second_image]


@pytest.mark.parametrize(('keys', 'remaining', 'expected'), [
    (('left', 'backspace'), [1], '[Image #1] 正文'),
    (('left', 'delete'), [0], '[Image #1] 正文'),
    (('left', 'clear_tail'), [0], '[Image #1] '),
    (('clear',), [], ''),
])
def test_image_markers_edit_as_single_units(monkeypatch, tmp_path, keys, remaining, expected):
    images = [tmp_path / 'one.png', tmp_path / 'two.png']
    clipboard = iter(images)
    monkeypatch.setattr(terminal, '_clipboard_image', lambda: next(clipboard))
    composer = terminal.Composer()
    composer.paste_clipboard(image=True)
    composer.paste_clipboard(image=True)
    composer.edit(('text', '正文'))
    composer.edit('left')
    composer.edit('left')
    for key in keys:
        composer.edit(key)
    draft, _ = composer.display_draft()
    assert draft.plain == expected
    assert composer.pasted_images == [images[index] for index in remaining]
    assert [(draft.plain[span.start:span.end], span.style) for span in draft.spans] == (
        [('[Image #1]', 'cyan')] if remaining else []
    )


def test_inline_paste_and_history_restore_keep_image_at_cursor(monkeypatch, tmp_path):
    image = tmp_path / 'one.png'
    monkeypatch.setattr(terminal, '_clipboard_image', lambda: image)
    composer = terminal.Composer()
    composer.history.append('上一条')
    composer.reset('前后')
    composer.edit('left')
    composer.paste_clipboard(image=True)
    composer.edit('left')
    composer.edit(('text', '文'))
    composer.edit('right')
    draft, cursor = composer.display_draft()
    assert draft.plain == '前文 [Image #1] 后'
    assert cursor == draft.plain.index('后')
    assert composer.text == '前文后'
    composer.edit('up')
    assert composer.text == '上一条' and not composer.pasted_images
    composer.edit('down')
    assert composer.display_draft()[0].plain == draft.plain
    assert composer.pasted_images == [image]


def test_model_picker_scrolls_confirms_and_cancels(monkeypatch, capsys):
    monkeypatch.setattr(terminal.Composer, 'active', lambda _: nullcontext())
    monkeypatch.setattr(terminal.Composer, 'size', staticmethod(lambda: os.terminal_size((80, 10))))
    composer = terminal.Composer()
    options = [f'model-{number}' for number in range(12)]
    keys = iter(['down', 'enter', 'escape'])
    monkeypatch.setattr(composer, 'key', lambda _: next(keys))
    assert composer.choose('选择模型', options, 9) == 10
    output = capsys.readouterr().out
    assert '› model-9' in output and '› model-10' in output
    assert composer.choose('选择模型', options, 10) is None
    assert not composer.drawn and not composer.matches


def test_composer_reads_fragmented_bracketed_paste_and_utf8_from_pty(monkeypatch):
    master, slave = pty.openpty()
    with os.fdopen(master, 'rb', buffering=0) as output, os.fdopen(slave, 'rb', buffering=0) as keyboard:
        monkeypatch.setattr(terminal.sys, 'stdin', keyboard)
        monkeypatch.setattr(terminal.Composer, 'available', True)
        composer = terminal.Composer()
        with composer.active():
            os.write(output.fileno(), b'\x1b[20')
            writer = Thread(target=os.write, args=(output.fileno(), '0~第一行\n\x02\x1b[D第二行\x1b[201~\n第三行\r'.encode()))
            # Force the first escape sequence to span two terminal reads.
            real_read = os.read

            def read(fd, size):
                data = real_read(fd, size)
                if data == b'\x1b[20':
                    writer.start()
                return data

            monkeypatch.setattr(terminal.os, 'read', read)
            for _ in range(80):
                key = composer.key(0.2)
                assert key is not None
                if key == 'enter':
                    break
                composer.edit(key)
            else:
                raise AssertionError('缺少提交键')
            writer.join(timeout=1)
            os.write(output.fileno(), b'\x1b[1;3A\x1b[1;2D')
            assert composer.key(0.2) == composer.key(0.2) == 'edit_queued'
        assert composer.text == '第一行\n[D第二行\n第三行'


def test_completion_hint_is_displayed_but_tab_inserts_only_skill_name(monkeypatch):
    open_stdout = StringIO()
    monkeypatch.setattr(terminal.sys, 'stdout', open_stdout)
    monkeypatch.setattr(open_stdout, 'fileno', lambda: 1)
    monkeypatch.setattr(terminal.os, 'get_terminal_size', lambda _: os.terminal_size((80, 24)))
    composer = terminal.Composer()
    composer.matches = [('$reader ', 8, '[文件] [格式]')]
    composer.render('你 > ')
    assert '$reader [文件] [格式]' in open_stdout.getvalue()
    composer.edit('tab')
    assert (composer.text, composer.cursor) == ('$reader ', 8)


def test_idle_completion_refresh_redraws_before_tab_can_select_changed_skill(monkeypatch, capsys):
    from contextlib import nullcontext

    monkeypatch.setattr(terminal.Composer, 'available', True)
    monkeypatch.setattr(terminal.Composer, 'active', lambda _: nullcontext())
    monkeypatch.setattr(terminal.os, 'get_terminal_size', lambda _: os.terminal_size((80, 24)))
    monkeypatch.setattr(terminal.sys.stdout, 'fileno', lambda: 1)
    composer = terminal.Composer()
    options = [('/read-old ', 10, '旧说明')]
    keys = iter([None, 'tab', 'enter'])

    def key(_timeout):
        event = next(keys)
        if event is None:
            assert re.search(r'/read-old +旧说明', capsys.readouterr().out)
            options[:] = [('/read-new ', 10, '新说明')]
        if event == 'tab':
            refreshed = capsys.readouterr().out
            assert '\r\x1b[2K\x1b[J' in refreshed
            assert re.search(r'/read-new +新说明', refreshed)
        return event

    monkeypatch.setattr(composer, 'key', key)
    assert composer.read('你 > ', '/read', lambda _: options) == '/read-new '


def test_live_reply_renders_latest_visible_markdown_beyond_first_screen(monkeypatch):
    stdout = StringIO()
    monkeypatch.setattr(terminal.sys, 'stdout', stdout)
    monkeypatch.setattr(terminal.Composer, 'size', staticmethod(lambda: os.terminal_size((50, 20))))
    composer = terminal.Composer()
    composer.status = '生成中 · Token 24'
    composer.preview = '段首标记\n\n' + ('旧段落\n\n' * 2500) + '| 标题 | 值 |\n| --- | --- |\n| 新行 | **粗体** |\n'

    composer.render('待发送 > ')

    output = stdout.getvalue()
    assert '新行' in output and '粗体' in output
    assert '段首标记' not in output and '**' not in output and '|' not in output
    assert '\x1b[19;1H' in output and '\x1b[20;1H' in output


def test_session_status_is_below_input_and_commands_are_not_echoed(monkeypatch, capsys):
    monkeypatch.setattr(terminal.Composer, 'available', True)
    monkeypatch.setattr(terminal.Composer, 'active', lambda _: nullcontext())
    monkeypatch.setattr(terminal.Composer, 'size', staticmethod(lambda: os.terminal_size((80, 12))))
    composer = terminal.Composer()
    composer.status = '就绪  ·  Token —'
    composer.session_status = 'fixture-model high · ~/project · 当前会话'
    monkeypatch.setattr(composer, 'key', lambda _: 'enter')
    echoed = []
    monkeypatch.setattr(composer, 'message', lambda speaker, text: echoed.append((speaker, text)))
    for command in ('/resume', ' /model fixture', '/unknown', '$reader'):
        assert composer.read_prompt('你 > ', command, lambda _: []) == command
    output = capsys.readouterr().out
    assert '\x1b[10;1H\x1b[2K就绪' in output
    assert '\x1b[11;1H\x1b[2K你 > ' in output
    assert '\x1b[12;1H\x1b[2Kfixture-model high · ~/project · 当前会话' in output
    assert not echoed
    assert composer.read_prompt('你 > ', '普通聊天', lambda _: []) == '普通聊天'
    assert echoed == [('你 >', '普通聊天')]


@pytest.mark.parametrize('height', [12, 8])
def test_chat_leaves_scrollback_and_mouse_selection_to_terminal(monkeypatch, height):
    stdout = StringIO()
    monkeypatch.setattr(terminal.sys, 'stdout', stdout)
    monkeypatch.setattr(terminal.Composer, 'size', staticmethod(lambda: os.terminal_size((64, height))))
    monkeypatch.setattr(terminal.Composer, 'available', True)
    monkeypatch.setenv('TERM', 'xterm-256color')
    master, slave = pty.openpty()
    with os.fdopen(master, 'rb', buffering=0) as host, os.fdopen(slave, 'rb', buffering=0) as keyboard:
        monkeypatch.setattr(terminal.sys, 'stdin', keyboard)
        composer = terminal.Composer()
        composer.status = '工作中 · Esc 中断'
        composer.palette_checked = True
        composer.reset('保留草稿')
        with composer.active():
            for index in range(24):
                composer.clear()
                composer.message('', f'历史消息 {index}', markdown=True)
                composer.render('› ')
            os.write(host.fileno(), b'\x1b')
            assert composer.key(0.2) == 'escape'
        assert composer.text == '保留草稿'
    output = stdout.getvalue()
    assert '历史消息 0' in output and '历史消息 23' in output
    assert '\x1b[?1049h' not in output and '\x1b[3J' not in output
    assert not re.search(r'\x1b\[\?(?:9|100[02356]|1015|1016)h', output)


def test_footer_renders_multiline_draft_as_real_lines(monkeypatch):
    stdout = StringIO()
    monkeypatch.setattr(terminal.sys, 'stdout', stdout)
    monkeypatch.setattr(terminal.Composer, 'size', staticmethod(lambda: os.terminal_size((50, 12))))
    composer = terminal.Composer()
    composer.status = '生成中 · Token 24'
    composer.session_status = 'model · ~/project · 当前会话'
    composer.reset('第一段\n第二段')

    composer.render('你 > ')

    output = stdout.getvalue()
    assert '\x1b[10;1H\x1b[2K你 > 第一段' in output
    assert '\x1b[11;1H\x1b[2K     第二段' in output
    assert '↵' not in output
    assert output.endswith('\x1b[11;12H')

    stdout.seek(0)
    stdout.truncate()
    draft = '开头\n' + '测试内容\n' * 12 + '最后一行'
    composer.reset(draft)
    composer.render('你 > ')
    output = stdout.getvalue()
    assert '开头' not in output
    assert '生成中 · Token 24' in output
    assert '最后一行' in output
    assert output.endswith('\x1b[11;14H')
    assert composer.text == draft


def test_search_panel_explains_task_wide_approval(monkeypatch):
    stdout = StringIO()
    monkeypatch.setattr(terminal.sys, 'stdout', stdout)
    monkeypatch.setattr(terminal.Composer, 'size', staticmethod(lambda: os.terminal_size((80, 24))))
    composer = terminal.Composer()
    composer.approval_url = 'Python asyncio examples'
    composer.approval_search = True
    composer.render('› ')
    output = stdout.getvalue()
    assert '允许搜索以下关键词' in output and 'Python asyncio examples' in output
    assert '允许读取 1 个' not in output and '搜索和读取公开网页' in output
    assert '30 分钟' in output and '› 2. 拒绝' in output


def test_approval_panel_replaces_footer_until_closed(monkeypatch):
    stdout = StringIO()
    monkeypatch.setattr(terminal.sys, 'stdout', stdout)
    monkeypatch.setattr(terminal.Composer, 'size', staticmethod(lambda: os.terminal_size((80, 24))))
    composer = terminal.Composer()
    composer.status = 'Token 24'
    composer.activity = '等待联网授权'
    composer.session_status = '当前会话'
    composer.preview = '正在查阅资料。'
    composer.reset('保留这段草稿')
    composer.approval_url = 'https://example.com/one\nhttps://example.com/two'
    composer.render('› ')
    output = stdout.getvalue()
    assert output.index('正在查阅资料。') < output.index('等待授权')
    assert all(text not in output for text in ('Token 24', '当前会话', '保留这段草稿'))
    assert '允许读取 2 个公开网页？' in output and 'Enter 确认 · Esc 拒绝' in output
    assert '1. 同意本任务联网 30 分钟' in output and '› 2. 拒绝' in output
    rows = [line.strip() for line in re.split(r'\x1b\[\d+;1H\x1b\[2K', output)[1:]]
    first_choice = next(i for i, line in enumerate(rows) if line.startswith('1. '))
    assert rows[first_choice - 1] == rows[first_choice + 1] == ''
    assert 'https://example.com/one' in output and 'https://example.com/two' in output

    stdout.seek(0)
    stdout.truncate()
    composer.approval_url = ''
    composer.render('› ')
    output = stdout.getvalue()
    assert output.startswith('\x1b8\r\x1b[J')
    assert '等待授权' not in output and '保留这段草稿' in output
    assert 'Token 24' in output and '当前会话' in output


def test_question_mark_opens_inline_keymap_and_escape_closes_it(monkeypatch):
    stdout = StringIO()
    monkeypatch.setattr(terminal.sys, 'stdout', stdout)
    monkeypatch.setattr(terminal.Composer, 'size', staticmethod(lambda: os.terminal_size((80, 24))))
    monkeypatch.setattr(terminal.Composer, 'available', True)
    monkeypatch.setattr(terminal.Composer, 'active', lambda _: nullcontext())
    composer = terminal.Composer()
    composer.status = '就绪 · Token —'
    composer.session_status = '当前会话'
    keys = iter([('text', '?'), None, 'escape', 'enter'])
    monkeypatch.setattr(composer, 'key', lambda _: next(keys))

    assert composer.read_prompt('你 > ', '', lambda _: []) == ''
    output = stdout.getvalue()
    assert '快捷键' in output
    assert 'Ctrl+J' in output
    assert all(arrow not in output for arrow in '↑↓←→')
    panel = output.split('快捷键', 1)[1]
    assert output.rfind('就绪 · Token —', 0, output.index('快捷键')) != -1
    assert re.search(r'\x1b\[\d+;1H\x1b\[2K\$', panel)
    assert '\x1b[23;1H\x1b[2K你 > ' in panel
    assert composer.handle_keymap(('text', '?'))
    lines = composer.keymap_lines(79, 20)
    heading, first, second = (line.plain for line in lines[1:4])
    first_start = second_start = 0
    for label, key1, key2, action1, action2 in (
        ('输入与编辑', 'Enter', 'Ctrl+J', '发送', '换行'),
        ('任务执行中', 'Enter', 'Tab', '补充本轮', '排到下轮'),
        ('会话选择器', 'Enter', 'Esc', '打开会话', '返回'),
        ('退出', 'Ctrl+C', 'Ctrl+D', '退出', '空草稿退出'),
    ):
        column = terminal.cell_len(heading[:heading.index(label)])
        first_key = first.index(key1, first_start)
        second_key = second.index(key2, second_start)
        assert terminal.cell_len(first[:first_key]) == terminal.cell_len(second[:second_key]) == column
        first_action = first.index(action1, first_key + len(key1))
        second_action = second.index(action2, second_key + len(key2))
        assert terminal.cell_len(first[:first_action]) == terminal.cell_len(second[:second_action])
        first_start = first_action + len(action1)
        second_start = second_action + len(action2)
    composer.handle_keymap('escape')
    assert 'Esc 关闭' in output
    assert '\x1b[?1049' not in output
    assert composer.keymap_offset is None
    assert '?' not in output


def test_keymap_keeps_question_marks_in_messages_and_paste(monkeypatch):
    monkeypatch.setattr(terminal.Composer, 'available', True)
    monkeypatch.setattr(terminal.Composer, 'active', lambda _: nullcontext())
    monkeypatch.setattr(terminal.Composer, 'size', staticmethod(lambda: os.terminal_size((80, 24))))
    composer = terminal.Composer()
    composer.status = '就绪'
    monkeypatch.setattr(composer, 'message', lambda *_: None)
    keys = iter([('text', '怎么用'), ('text', '?'), 'enter', 'paste_start', ('text', '?'), 'paste_end', 'enter'])
    monkeypatch.setattr(composer, 'key', lambda _: next(keys))
    assert composer.read_prompt('你 > ', '', lambda _: []) == '怎么用?'
    assert composer.read_prompt('你 > ', '', lambda _: []) == '?'
    assert composer.keymap_offset is None


def test_codex_style_transcript_uses_hanging_indents_and_tool_colors(monkeypatch):
    class TerminalOutput(StringIO):
        def isatty(self):
            return True

    stdout = TerminalOutput()
    monkeypatch.setattr(terminal.sys, 'stdout', stdout)
    monkeypatch.setattr(terminal.Composer, 'size', staticmethod(lambda: os.terminal_size((44, 16))))
    monkeypatch.setenv('TERM', 'xterm-256color')
    monkeypatch.setenv('COLORTERM', 'truecolor')
    monkeypatch.delenv('NO_COLOR', raising=False)
    composer = terminal.Composer()
    composer.background = (30, 30, 30)
    composer.message('你', '第一行\n第二行')
    composer.message('', '第一段 **粗体**\n\n第二段 `code`', markdown=True)
    composer.tool_result('read', '完成', '已返回', 'notes.md')
    composer.tool_result('bash', '未完成')
    output = stdout.getvalue()
    plain = terminal.Text.from_ansi(output).plain
    assert '\x1b[48;2;66;66;66m' in output
    assert '› 第一行' in plain and '\n  第二行' in plain
    lines = [line.rstrip() for line in plain.splitlines()]
    first = lines.index('• 第一段 粗体')
    assert lines[first:first + 3] == ['• 第一段 粗体', '', '  第二段 code']
    assert '运行 read notes.md · 已返回' in plain
    assert '\x1b[2m运行 read' in output
    assert '\x1b[31m运行失败' in output
    assert '运行失败 bash' in plain


def test_web_tool_activity_is_plain_dim_and_single_line(monkeypatch):
    stdout = StringIO()
    monkeypatch.setattr(terminal.sys, 'stdout', stdout)
    monkeypatch.setattr(stdout, 'isatty', lambda: True)
    monkeypatch.setattr(terminal.Composer, 'size', staticmethod(lambda: os.terminal_size((120, 24))))
    monkeypatch.setenv('TERM', 'xterm-256color')
    monkeypatch.delenv('NO_COLOR', raising=False)
    composer = terminal.Composer()
    urls = 'https://example.com/one\nhttps://example.com/two'
    composer.tool_result('web_fetch', '完成', '返回 80 字符', urls)
    composer.tool_result('bash', '完成', detail='git status --short')
    ansi = stdout.getvalue()
    assert '\x1b[2m读取网页' in ansi
    assert all(not span.style.underline for span in terminal.Text.from_ansi(ansi).spans
               if isinstance(span.style, terminal.Style))
    assert terminal.Text.from_ansi(ansi).plain.splitlines() == [
        '读取网页（2 个） https://example.com/one · https://example.com/two · 返回 80 字符',
        '已运行 git status --short',
    ]

    stdout.seek(0)
    stdout.truncate(0)
    composer.active_tools['fetch'] = ('web_fetch', urls)
    composer.draw_bottom(os.terminal_size((28, 12)), [terminal.Text('› ')])
    preview = terminal.Text.from_ansi(stdout.getvalue()).plain
    assert re.search(r'正在读取网页（2 个） https?[^\n]*…\n', preview)


def test_transcript_markdown_indents_and_spaces_list_items(monkeypatch):
    stdout = StringIO()
    monkeypatch.setattr(terminal.sys, 'stdout', stdout)
    monkeypatch.setattr(terminal.Composer, 'size', staticmethod(lambda: os.terminal_size((80, 24))))
    terminal.Composer().message('', '## 核对标题\n\n第一段 **粗体**，还有 `code`。\n\n'
                                   '- 第一项\n- 第二项\n\n> 引用原文\n\n'
                                   '```python,example\nprint(42)\n```\n\n检查结束。', markdown=True)
    assert [line.rstrip() for line in stdout.getvalue().splitlines()][:11] == [
        '• 核对标题', '', '  第一段 粗体，还有 code。', '', '  • 第一项', '', '  • 第二项', '',
        '  > 引用原文', '', '  print(42)',
    ]


def test_transcript_wraps_wide_chinese_tables_without_losing_text(monkeypatch, capsys):
    details = ('按提纲生成带目录、标题层级、页码、表格、页眉的正式文档。'
               '比较并修改已有文档，保留修订记录和批注，再检查导出版式。')
    markdown = ('## 办公技能\n\n| Skill | 用途 | 具体能帮你做的事 |\n|---|---|---|\n'
                f'| `docx` | Word 文档读写与编辑 | {details} |\n'
                '| `xlsx` | Excel 表格创建、编辑、分析 | 从零建表并验证公式。 |')
    row_heights = {}
    for width in (50, 100, 200):
        monkeypatch.setattr(terminal.Composer, 'size', staticmethod(lambda: os.terminal_size((width, 24))))
        composer = terminal.Composer()
        composer.message('', markdown, markdown=True)
        transcript = capsys.readouterr().out.splitlines()
        start = next(index for index, line in enumerate(transcript) if 'docx' in line)
        end = next(index for index, line in enumerate(transcript) if 'xlsx' in line)
        assert transcript[0].strip() == '• 办公技能'
        assert not transcript[end - 1].strip()
        column = terminal.cell_len(transcript[start].split('按', 1)[0])
        parts = [''.join(chop_cells(line, column)[1:]).strip() for line in transcript[start:end - 1]]
        assert ''.join(parts) == details
        rendered_width = max(terminal.cell_len(line) for line in transcript)
        assert rendered_width < width
        if width == 200:
            assert rendered_width > 114
        row_heights[width] = len(parts)
    assert row_heights[50] > row_heights[100] > row_heights[200] == 1


def test_transcript_keeps_short_tables_compact_on_wide_terminals(monkeypatch, capsys):
    monkeypatch.setattr(terminal.Composer, 'size', staticmethod(lambda: os.terminal_size((200, 24))))
    composer = terminal.Composer()
    composer.message('', '| Skill | 用途 |\n|---|---|\n| `pdf` | 读写 |', markdown=True)
    transcript = capsys.readouterr().out.splitlines()
    assert any(re.search(r'pdf +读写', line) for line in transcript)
    assert max(terminal.cell_len(line) for line in transcript) < 24


def test_pending_messages_show_above_prompt_without_becoming_history(monkeypatch, capsys):
    monkeypatch.setattr(terminal.Composer, 'size', staticmethod(lambda: os.terminal_size((80, 24))))
    composer = terminal.Composer()
    composer.status = '工作中'
    composer.pending_steers = ('这轮只给结论', '再补一张表')
    composer.queued_messages = ('下一轮写文档', '再下一轮校对')
    composer.render('› ')
    screen = capsys.readouterr().out
    assert screen.index('将在下一次工具调用后发送') < screen.index('这轮只给结论') < screen.index('再补一张表') < screen.index('排队中的后续消息')
    assert screen.index('下一轮写文档') < screen.index('再下一轮校对') < screen.index('Shift+←') < screen.rindex('› ')
    assert not composer.history and not composer.text


def test_chat_footer_preserves_session_and_does_not_repeat_marker_when_draft_scrolls(monkeypatch):
    stdout = StringIO()
    monkeypatch.setattr(terminal.sys, 'stdout', stdout)
    monkeypatch.setattr(terminal.Composer, 'size', staticmethod(lambda: os.terminal_size((40, 12))))
    composer = terminal.Composer()
    composer.command_input = True
    composer.status = '就绪'
    composer.session_status = 'deepseek-flash high · /home/user/very-long/path/project · 新会话'
    composer.render('› ')
    output = stdout.getvalue()
    assert '› 输入你的问题或任务' in output
    assert '…/project · 新会话' in output
    assert composer.text == '' and output.endswith('\x1b[10;3H')

    stdout.seek(0)
    stdout.truncate()
    composer.reset('第一行\n' + '中间\n' * 10 + '最后一行')
    composer.render('› ')
    output = stdout.getvalue()
    assert '›' not in output and '第一行' not in output
    assert '最后一行' in output and output.endswith('\x1b[10;11H')


def test_activity_line_stays_above_input_and_session_metadata(monkeypatch, capsys):
    monkeypatch.setattr(terminal.Composer, 'size', staticmethod(lambda: os.terminal_size((80, 12))))
    composer = terminal.Composer()
    composer.status = 'Token 24'
    composer.activity = '等待授权'
    composer.session_status = 'fixture-model · ~/project · 当前会话'
    composer.render('你 > ')
    output = capsys.readouterr().out
    assert '\x1b[9;1H\x1b[2K• 等待授权' in output
    assert '\x1b[10;1H\x1b[2KToken 24' in output
    assert '\x1b[11;1H\x1b[2K你 > ' in output
    assert '\x1b[12;1H\x1b[2Kfixture-model' in output


def test_directory_trust_overlay_keeps_safe_selection_and_draft(monkeypatch, capsys):
    monkeypatch.setattr(terminal.Composer, 'active', lambda _: nullcontext())
    monkeypatch.setattr(terminal.Composer, 'size', staticmethod(lambda: os.terminal_size((50, 9))))
    composer = terminal.Composer()
    composer.status = 'Token 24'
    composer.reset('保留草稿')
    composer.cursor = 2
    keys = iter(['paste_start', ('text', '1'), 'enter', 'paste_end', 'enter'])
    monkeypatch.setattr(composer, 'key', lambda _: next(keys))

    assert composer.choose('是否信任此项目目录？', ['始终信任', '仅本次信任', '取消'], 2,
                           details=['/workspace/project'], numbered=True) == 2
    assert (composer.text, composer.cursor) == ('保留草稿', 2)
    output = capsys.readouterr().out
    assert '› 3. 取消' in output and '/workspace/project' in output
    assert '1. 始终信任' in output and '2. 仅本次信任' in output and 'Esc 返回' in output
    assert 'Token 24' not in output and '保留草稿' not in output


def test_fetch_result_keeps_each_target_and_wraps_long_urls(monkeypatch, capsys):
    monkeypatch.setattr(terminal.Composer, 'size', staticmethod(lambda: os.terminal_size((42, 12))))
    terminal.Composer().tool_result('web_fetch', '未完成', detail=(
        'https://example.com/' + 'a' * 90 + '/end\nhttps://example.org/two'))
    output = capsys.readouterr().out
    assert '网页读取失败（2 个）' in output and '/end' in output
    assert 'https://example.org/two' in output
    assert all(terminal.cell_len(line) <= 42 for line in output.splitlines())


def test_session_picker_keeps_selection_and_footer_at_different_sizes():
    sessions = [{'session_id': index, 'directory': f'/workspace/{index // 2}/project-{index // 2}',
                 'title': f'同步记录 {index} ' + '中文标题' * 8, 'status': 'completed',
                 'updated_at': '2026-12-09T15:04:00+08:00'} for index in range(12)]
    for width, height in [(120, 26), (60, 18), (38, 8), (24, 4), (20, 2)]:
        lines, start = terminal.session_picker_lines(sessions, 9, 0, width, height,
                                                       directory_label=lambda item: item['directory'],
                                                       title='恢复会话', scope='所有项目')
        assert len(lines) == height
        assert all(line.cell_len <= width for line in lines)
        assert start <= 9 and any('› 同步记录 9' in line.plain for line in lines)
        if height >= 3:
            assert lines[-1].plain.startswith('  ↑↓ 选择')
        if width >= 60:
            selected = next(index for index, line in enumerate(lines) if '› 同步记录 9' in line.plain)
            assert '#9 · 已完成 · 2026-12-09' in lines[selected + 1].plain


def test_resume_and_slash_menu_share_full_row_background(monkeypatch):
    monkeypatch.setenv('TERM', 'xterm-256color')
    monkeypatch.setenv('COLORTERM', 'truecolor')
    monkeypatch.delenv('NO_COLOR', raising=False)
    stdout = StringIO()
    monkeypatch.setattr(terminal.sys, 'stdout', stdout)
    monkeypatch.setattr(stdout, 'isatty', lambda: True)
    size = os.terminal_size((64, 18))
    for background in ((48, 10, 36), (250, 250, 250)):
        composer = terminal.Composer()
        composer.background = background
        console, _, (panel, _) = composer.transcript_console(size.columns)
        selection = console.get_style('cli.selection')
        assert panel.bgcolor != selection.bgcolor and not selection.reverse
        sessions = [{'session_id': 9, 'status': 'completed', 'title': '中文会话'}]
        rows, _ = terminal.session_picker_lines(sessions, 0, 0, size.columns, size.lines,
                                                 directory_label=lambda _: '/workspace',
                                                 title='恢复会话', scope='所有项目')
        console.print(*rows, sep='\n', crop=False)
        composer.reset('/')
        composer.matches = [('/resume ', 8, '恢复会话')]
        console.print(*composer.completion_lines(size.columns, 1), crop=False)
        composer.render_choices(size, '是否信任此项目目录？', ['始终信任', '取消'], 1, numbered=True)
        output = stdout.getvalue()
        lines = [terminal.Text.from_ansi(line) for line in re.split(r'\n|\x1b\[\d+;1H\x1b\[2K', output)]
        command_selection = console.get_style('cli.command.selection')
        for label, width, expected in [('› 中文会话', size.columns, command_selection),
                                       ('› /resume', size.columns, command_selection),
                                       ('› 2. 取消', size.columns - 1, selection)]:
            row = next(line for line in lines if label in line.plain)
            assert row.cell_len == width
            assert row.spans[-1].end == len(row.plain)
            assert all(span.style.bgcolor == expected.bgcolor for span in row.spans)
            assert all(not span.style.reverse for span in row.spans)
        stdout.seek(0)
        stdout.truncate(0)


def test_chat_footer_fits_metrics_on_one_row(monkeypatch, capsys):
    monkeypatch.setattr(terminal.Composer, 'size', staticmethod(lambda: os.terminal_size((42, 16))))
    composer = terminal.Composer()
    composer.status = 'Token 12,800  ·  字符上下文剩 52%  ·  回合 4/8  ·  工具 2/4'
    composer.session_status = 'deepseek high · ~/project · 任务会话'
    composer.activity = '工作中（12 秒 · Esc 中断）'
    composer.render('› ')
    screen = capsys.readouterr().out
    assert '工作中' in screen and 'Token 12,800  ·  字符上下文剩 52%' in screen
    assert '回合 4/8' not in screen and '工具 2/4' not in screen
    assert screen.index('工作中') < screen.index('Token 12,800') < screen.index('deepseek high')



def test_ctrl_v_uses_file_uri_when_native_image_clipboard_is_unavailable(monkeypatch, tmp_path):
    image = tmp_path / '微信截图.png'
    image.write_bytes(b'PNG')
    composer = terminal.Composer()
    composer.reset('分析 ')
    monkeypatch.setattr(terminal, '_clipboard_image', lambda: None)
    monkeypatch.setattr(terminal, '_clipboard_text', lambda: image.as_uri() + '\n')
    assert composer.paste_clipboard(image=True) is True
    assert composer.text == '分析 '
    assert len(composer.pasted_images) == 1
    assert composer.pasted_images[0].read_bytes() == image.read_bytes()


def test_clipboard_image_falls_back_to_wayland_and_xclip(monkeypatch, tmp_path):
    calls = []
    image = b'\x89PNG\r\n'

    class Result:
        stdout = image

    monkeypatch.setattr(terminal.subprocess, 'run', lambda command, **kwargs: (
        calls.append(command) or Result() if command == ('wl-paste', '--type', 'image/png')
        else (_ for _ in ()).throw(FileNotFoundError())))
    import builtins
    real_import = builtins.__import__
    def import_without_tkinter(name, *args, **kwargs):
        if name == 'tkinter':
            raise ImportError('test fallback')
        return real_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', import_without_tkinter)
    path = terminal._clipboard_image()
    assert path is not None and path.read_bytes() == image
    assert calls == [('wl-paste', '--type', 'image/png')]


def test_slash_menu_scrolls_and_selects_beyond_eight(monkeypatch):
    monkeypatch.setattr(terminal.Composer, 'available', True)
    monkeypatch.setattr(terminal.Composer, 'active', lambda _: nullcontext())
    composer = terminal.Composer()
    composer.status = ''
    options = [(f'/test{i} ', 7, '说明') for i in range(12)]
    keys = iter(['down'] * 10 + ['enter'])

    def key(_):
        lines = composer.completion_lines(28, 3)
        assert len(lines) == 3
        assert len({line.plain.index('说明') for line in lines}) == 1
        chosen, = (line for line in lines if line.plain.startswith('›'))
        assert chosen.plain.startswith(f'› /test{composer.index} ')
        assert chosen.cell_len == 28 and chosen.style == 'cli.command.selection'
        return next(keys)

    monkeypatch.setattr(composer, 'key', key)
    assert composer.read_prompt('› ', '/test', lambda _: options) == '/test10'


@pytest.mark.parametrize(('background', 'selection_color'), [
    ((30, 30, 30), '#294565'), ((255, 255, 255), '#e1edf9'),
])
@pytest.mark.parametrize('no_color', [False, True])
def test_slash_menu_and_session_status_follow_terminal_palette(monkeypatch, background, selection_color, no_color):
    monkeypatch.setenv('TERM', 'xterm-256color')
    monkeypatch.setenv('COLORTERM', 'truecolor')
    monkeypatch.delenv('NO_COLOR', raising=False)
    if no_color:
        monkeypatch.setenv('NO_COLOR', '1')
    stdout = StringIO()
    monkeypatch.setattr(terminal.sys, 'stdout', stdout)
    monkeypatch.setattr(stdout, 'isatty', lambda: True)
    monkeypatch.setattr(terminal.Composer, 'size', staticmethod(lambda: os.terminal_size((44, 14))))
    composer = terminal.Composer()
    composer.background = background
    composer.command_input = True
    composer.status = ''
    composer.session_status = 'model high · /home/user/long/path/project · 中文会话'
    composer.reset('/')
    composer.matches = [('/help ', 6, '帮助'), ('/model ', 7, '切换模型')]
    composer.render('› ')

    lines = [terminal.Text.from_ansi(line) for line in re.split(r'\x1b\[\d+;1H\x1b\[2K', stdout.getvalue())]
    selected = next(line for line in lines if line.plain.startswith('› /help'))
    other = next(line for line in lines if line.plain.startswith('  /model'))
    status = next(line for line in lines if '中文会话' in line.plain)
    assert 'model high · …/project · 中文会话' in status.plain
    assert selected.cell_len == 43 and selected.spans[-1].end == len(selected.plain)
    assert all(not span.style.bgcolor for span in other.spans)
    assert all(not span.style.reverse for span in selected.spans)
    if no_color:
        assert all(not (span.style.color or span.style.bgcolor) for line in (selected, status) for span in line.spans)
        return
    assert all(span.style.bgcolor == terminal.Style(bgcolor=selection_color).bgcolor for span in selected.spans)
    assert all(span.style.dim and not span.style.bgcolor for span in status.spans)


def test_mixed_clipboard_and_pending_reply_keep_image_order(monkeypatch, tmp_path):
    composer = terminal.Composer()
    monkeypatch.setattr(terminal.tempfile, 'tempdir', str(tmp_path))
    monkeypatch.setattr(terminal, '_gtk_clipboard',
                        lambda mode: b'image/png\npng' if mode == 'image' else '文字'.encode())
    composer.edit_pending('paste_image')
    composer.edit_pending('paste_text')
    assert composer.edit_pending('enter') and composer.input_notice
    draft = composer.snapshot()
    composer.reset(draft)
    assert composer.text == '文字' and composer.pasted_images[0].read_bytes() == b'png'
    assert composer.display_draft()[0].plain == '[Image #1] 文字'
    for _ in range(3):
        assert composer.paste_clipboard(image=True)
    assert not composer.paste_clipboard(image=True)
    assert len(composer.pasted_images) == 4 and '4' in composer.input_notice
    assert len(list(tmp_path.iterdir())) == 4


def test_oversize_paste_preserves_input(monkeypatch):
    composer = terminal.Composer()
    composer.reset('保留')
    monkeypatch.setattr(terminal, '_IMAGE_LIMIT', 2)
    monkeypatch.setattr(terminal, '_gtk_clipboard', lambda _: b'image/png\n123')
    assert not composer.paste_clipboard(image=True)
    assert '10 MiB' in composer.input_notice and composer.text == '保留' and not composer.pasted_images


def test_chunked_native_paste_only_commits_text_at_end():
    composer = terminal.Composer()
    composer.edit('paste_start')
    composer.edit(('text', '第一行\r'))
    assert composer.text == ''
    composer.edit(('text', '\n第二行\x16'))
    composer.edit('paste_end')
    assert composer.text == '第一行\n第二行' and not composer.pasted_images


@pytest.mark.parametrize('accept', ['enter', 'tab', 'escape'])
def test_skill_list_filters_and_fills_composer_without_submitting(monkeypatch, accept):
    composer = terminal.Composer()
    composer.status = ''
    monkeypatch.setattr(terminal.Composer, 'available', True)
    monkeypatch.setattr(composer, 'active', nullcontext)
    frames = []
    monkeypatch.setattr(composer, 'draw_bottom', lambda _size, lines, **_: frames.append(lines))
    keys = iter([('text', 'reader'), 'down', accept])
    monkeypatch.setattr(composer, 'key', lambda _: next(keys))
    assert composer.choose_skill([('alpha-reader', '阅读'), ('beta-reader', '查阅'), ('writer', '写作')]) == (
        None if accept == 'escape' else '$beta-reader ')
    assert not composer.skill_picker
    frame = frames[-1]
    rows = [row for row in frame if '[Skill]' in row.plain]
    assert len(rows) == 2 and rows[1].plain.startswith('› beta-reader')
    assert rows[0].plain.index('[Skill]') == rows[1].plain.index('[Skill]')
    assert rows[1].style == 'cli.command.selection'
    assert next(i for i, row in enumerate(frame) if 'enter insert' in row.plain) < next(
        i for i, row in enumerate(frame) if '$reader' in row.plain)


def test_skill_list_shows_eight_rows_and_scroll_indicators():
    composer = terminal.Composer()
    composer.matches = [(f'$skill-{i:02} ', 10, 'A description') for i in range(10)]
    composer.index = 8
    rows = composer.skill_popup_lines(72, 11)
    assert len(rows) == 11
    assert rows[0].plain == '↑' and rows[-2].plain == '↓'
    assert rows[1].plain.startswith('  skill-01') and rows[-3].plain.startswith('› skill-08')


@pytest.mark.parametrize('prefix', ['/', '$'])
def test_command_and_skill_completion_share_highlight_and_description_column(prefix):
    composer = terminal.Composer()
    composer.reset(prefix)
    composer.matches = [(prefix + 'short ', 7, '简介甲'), (prefix + 'longer ', 8, '简介乙')]
    chosen, other = composer.completion_lines(40, 8)
    assert chosen.style == 'cli.command.selection' and chosen.cell_len == 40
    assert chosen.plain.index('简介甲') == other.plain.index('简介乙')


def test_space_rail_preserves_active_row_and_sanitizes_titles():
    from personal_ai.interfaces.cli import navigation
    summary = {'daily_chat': {'active_session_id': 2}, 'work_tasks': {'pending_approval': 1}}
    items = [{'session_id': f'daily-chat:{i}', 'title': '聊天\x1b[H\n' + str(i)} for i in range(25)]
    rows, split, index = navigation.destinations(items, summary, '', False)
    assert index == 2 and rows[split][0] == 'hub'
    for width in (26, 72, 116):
        for selected in (0, index, 23, split):
            lines = list(navigation.sidebar(os.terminal_size((width, 10)), rows, split, selected, summary, '会话', []))
            assert len(lines) <= 9 and all(line.cell_len < width and '\x1b' not in line.plain for line in lines)
            assert any(line.plain.startswith('› ') for line in lines)


def test_left_shortcut_only_when_empty(monkeypatch):
    monkeypatch.setattr(terminal.Composer, 'available', True)
    monkeypatch.setattr(terminal.Composer, 'active', lambda _: nullcontext())
    composer = terminal.Composer()
    composer.track_focus = True
    keys = iter(['left', ('text', '好'), 'enter', 'left'])
    monkeypatch.setattr(composer, 'key', lambda _: next(keys))
    assert composer.read_prompt('› ', '你好', lambda _: []) == '你好好'
    assert not composer.quick_navigation
    assert composer.read_prompt('› ', '', lambda _: []) == '/resume'
    assert composer.quick_navigation
