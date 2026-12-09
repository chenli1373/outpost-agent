from io import StringIO
from contextlib import nullcontext
import os
import pty
from threading import Thread

from personal_ai.interfaces.cli import terminal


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
            writer = Thread(target=os.write, args=(output.fileno(), '0~第一行\n\x02\x1b[D第二行\x1b[201~\n'.encode()))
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
        assert composer.text == '第一行\n[D第二行'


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
            assert '/read-old 旧说明' in capsys.readouterr().out
            options[:] = [('/read-new ', 10, '新说明')]
        if event == 'tab':
            refreshed = capsys.readouterr().out
            assert '\r\x1b[2K\x1b[J' in refreshed
            assert '/read-new 新说明' in refreshed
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
