"""Terminal composer for interactive Runtime sessions."""

import codecs
import os
import re
import select
import sys
import termios
import tty
from contextlib import contextmanager
from itertools import zip_longest
from textwrap import indent
from time import monotonic, sleep

from rich.cells import cell_len, chop_cells, set_cell_size
from pygments.token import Comment, Keyword, Name, Number, Operator, String, Token
from rich.align import Align
from rich.console import Console
from rich.markdown import Heading, Markdown
from rich.padding import Padding
from rich.style import Style
from rich.syntax import ANSISyntaxTheme
from rich.text import Text
from rich.theme import Theme


_ESCAPE_KEYS = {b'\x1b[200~': 'paste_start', b'\x1b[201~': 'paste_end', b'\x1b[A': 'up',
                b'\x1b[B': 'down', b'\x1b[C': 'right', b'\x1b[D': 'left',
                b'\x1b[1;3A': 'edit_queued', b'\x1b[1;2D': 'edit_queued',
                b'\x1b\n': 'newline', b'\x1b\r': 'newline'}
_PASTE_ESCAPE_KEYS = {b'\x1b[201~': 'paste_end'}


_BACKGROUND_REPLY = re.compile(rb'\x1b\]11;rgb:([0-9a-fA-F]{2,4})/([0-9a-fA-F]{2,4})/([0-9a-fA-F]{2,4})(?:\x07|\x1b\\)')
# Codex selects Catppuccin Mocha or Latte based on the terminal background.
_MOCHA = '#f38ba8 #eba0ac #fab387 #f9e2af #a6e3a1 #94e2d5 #74c7ec #89b4fa #b4befe #cba6f7 #9399b2'
_LATTE = '#d20f39 #e64553 #fe640b #df8e1d #40a02b #179299 #209fb5 #1e66f5 #7287fd #8839ef #7c7f93'


def print_terminal_block(text, *, flush=False, error=False):
    block = indent(text.strip('\n'), '  ')
    if error and sys.stdout.isatty() and 'NO_COLOR' not in os.environ:
        block = '\x1b[31m' + block + '\x1b[39m'
    print(block, end='\n\n', flush=flush)


class TranscriptHeading(Heading):
    LEVEL_ALIGN = {}


class TranscriptMarkdown(Markdown):
    elements = {**Markdown.elements, 'heading_open': TranscriptHeading}


def transcript_theme(light):
    red, maroon, peach, yellow, green, teal, sapphire, blue, lavender, mauve, muted = (
        _LATTE if light else _MOCHA).split()
    markdown = Theme({
        'markdown.h1': f'bold underline {red}', 'markdown.h2': f'bold {peach}',
        'markdown.h3': f'bold italic {yellow}', 'markdown.h4': f'italic {green}',
        'markdown.h5': f'italic {sapphire}', 'markdown.h6': f'italic {lavender}',
        'markdown.strong': f'bold {maroon}', 'markdown.em': f'italic {maroon}',
        'markdown.code': green, 'markdown.block_quote': green,
        'markdown.list': 'none', 'markdown.item.bullet': teal, 'markdown.item.number': blue,
        'markdown.link': f'underline {blue}', 'markdown.link_url': f'underline {blue}',
        'markdown.table.border': 'dim', 'markdown.table.header': f'bold {lavender}',
    })
    code = ANSISyntaxTheme({Token: Style(), Comment: Style(color=muted, italic=True),
                          Keyword: Style(color=mauve), Name.Function: Style(color=blue),
                          Name.Builtin: Style(color=red), Name.Class: Style(color=yellow),
                          String: Style(color=green), Number: Style(color=peach), Operator: Style(color=teal)})
    return markdown, code


class Composer:
    def __init__(self):
        self.history = []
        self.waiting = b''
        self.decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        self.text = ''
        self.cursor = 0
        self.pasting = False
        self.index = 0
        self.history_index = 0
        self.history_draft = ''
        self.matches = []
        self.dismissed = None
        self.drawn = False
        self.on_idle = None
        self.status = None
        self.session_status = ''
        self.command_input = False
        self.footer = False
        self.preview = ''
        self.background = None
        self.palette_checked = False
        self.palette = None
        self.drawn_size = None
        self.keymap_offset = None

    @property
    def available(self):
        return sys.stdin.isatty() and sys.stdout.isatty()

    def reset(self, text=''):
        self.text = text
        self.cursor = len(text)
        self.index = 0
        self.history_index = len(self.history)
        self.history_draft = text
        self.matches = []
        self.dismissed = None
        self.keymap_offset = None

    @contextmanager
    def alternate_screen(self):
        self.clear()
        print('\x1b[?1049h', end='', flush=True)
        status, on_idle = self.status, self.on_idle
        self.status, self.on_idle = None, None
        try:
            yield
        finally:
            self.clear()
            self.status, self.on_idle = status, on_idle
            print('\x1b[?1049l', end='', flush=True)

    @contextmanager
    def active(self):
        if not self.available:
            yield
            return
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
        tty.setcbreak(fd, termios.TCSANOW)
        try:
            # Keep Enter (CR) distinct from Ctrl+J (LF) in cbreak mode.
            active = termios.tcgetattr(fd)
            active[0] &= ~(termios.ICRNL | termios.INLCR | termios.IGNCR)
            termios.tcsetattr(fd, termios.TCSANOW, active)
            if self.status is not None and not self.palette_checked:
                self.read_background(fd)
            print('\x1b[?2004h', end='', flush=True)
            yield
        finally:
            print('\x1b[?2004l', end='', flush=True)
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)

    def key(self, timeout):
        if not self.available:
            sleep(timeout)
            return None
        fd = sys.stdin.fileno()
        if not self.waiting:
            if not select.select([fd], [], [], timeout)[0]:
                return None
            self.waiting = os.read(fd, 4096)
            if not self.waiting:
                raise EOFError
        if self.palette_checked and (match := _BACKGROUND_REPLY.match(self.waiting)):
            self.update_background(match.groups())
            self.waiting = self.waiting[match.end():]
            return None
        if self.waiting.startswith(b'\x1b'):
            escape_keys = _PASTE_ESCAPE_KEYS if self.pasting else _ESCAPE_KEYS
            while (self.waiting not in escape_keys
                   and any(seq.startswith(self.waiting) for seq in escape_keys)
                   and select.select([fd], [], [], 0.035)[0]):
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                self.waiting += chunk
            for seq, name in escape_keys.items():
                if self.waiting.startswith(seq):
                    self.waiting = self.waiting[len(seq):]
                    return name
            if not self.pasting:
                self.waiting = self.waiting[1:]
                return 'escape'
        byte = self.waiting[:1]
        self.waiting = self.waiting[1:]
        if self.pasting:
            return ('text', self.decoder.decode(byte).replace('\r', '\n'))
        special = {b'\n': 'newline', b'\r': 'enter', b'\t': 'tab', b'\x7f': 'backspace',
                   b'\x04': 'eof', b'\x07': 'detach', b'\x12': 'rename', b'\x15': 'clear', b'\x0b': 'clear_tail',
                   b'\x01': 'all_projects', b'\x02': 'current_branch', b'\x16': 'preview', b'\x17': 'all_worktrees'}
        return special.get(byte) or ('text', self.decoder.decode(byte))

    def edit(self, key):
        if key in ('paste_start', 'paste_end'):
            self.pasting = key == 'paste_start'
        elif key == 'escape' and self.matches:
            self.dismissed = self.text
            self.matches = []
        elif key in ('up', 'down') and self.matches:
            self.index = (self.index + (-1 if key == 'up' else 1)) % len(self.matches)
        elif key == 'tab' and self.matches:
            self.text, self.cursor = self.matches[self.index][:2]
            self.dismissed = self.text
            self.matches = []
        elif key in ('up', 'down'):
            if self.history_index == len(self.history):
                self.history_draft = self.text
            self.history_index = min(len(self.history), max(0, self.history_index + (-1 if key == 'up' else 1)))
            self.text = (self.history_draft if self.history_index == len(self.history)
                         else self.history[self.history_index])
            self.cursor = len(self.text)
        elif key in ('left', 'right'):
            self.cursor = min(len(self.text), max(0, self.cursor + (-1 if key == 'left' else 1)))
        elif key == 'backspace' and self.cursor:
            self.text = self.text[:self.cursor - 1] + self.text[self.cursor:]
            self.cursor -= 1
        elif key == 'clear':
            self.text, self.cursor = '', 0
        elif key == 'clear_tail':
            self.text = self.text[:self.cursor]
        elif key == 'newline' or isinstance(key, tuple):
            chars = '\n' if key == 'newline' else key[1]
            chars = ''.join(char for char in chars if char.isprintable() or char in '\n\t')
            self.text = self.text[:self.cursor] + chars + self.text[self.cursor:]
            self.cursor += len(chars)
        elif key == 'eof' and not self.text:
            raise EOFError

    def read_background(self, fd):
        self.palette_checked = True
        print('\x1b]11;?\x1b\\', end='', flush=True)
        deadline = monotonic() + 0.08
        received = b''
        while monotonic() < deadline and select.select([fd], [], [], max(0, deadline - monotonic()))[0]:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            received += chunk
            if match := _BACKGROUND_REPLY.search(received):
                self.update_background(match.groups())
                received = received[:match.start()] + received[match.end():]
                break
        self.waiting += received

    def update_background(self, components):
        self.background = tuple(round(int(part, 16) * 255 / (16 ** len(part) - 1)) for part in components)
        self.palette = None
        self.drawn_size = None

    def transcript_console(self, width):
        if self.palette is None:
            background = self.background
            if background is None:
                # Some terminals report light/dark via COLORFGBG but do not answer OSC 11.
                light = os.environ.get('COLORFGBG', '').split(';')[-1] in {'7', '15'}
                background = (255, 255, 255) if light else (30, 30, 30)
            light = sum(channel * weight for channel, weight in zip(background, (299, 587, 114))) >= 128_000
            # Codex gives the composer and submitted messages slightly different shades.
            foreground = 0 if light else 255
            fills = []
            for alpha in ((0.04, 0.02) if light else (0.12, 0.16)):
                shade = tuple(round(value + (foreground - value) * alpha) for value in background)
                fills.append(Style(bgcolor='#%02x%02x%02x' % shade))
            self.palette = transcript_theme(light), fills
        (theme, code), fills = self.palette
        return Console(file=sys.stdout, width=width, theme=theme, safe_box=True), code, fills

    def markdown(self, console, code, text):
        markdown = TranscriptMarkdown(text, code_theme=code, hyperlinks=False)
        console.print(Padding(markdown, (0, 2)))

    def message(self, speaker, text, *, markdown=False):
        console, code, (_, background) = self.transcript_console(self.size().columns)
        if markdown:
            self.markdown(console, code, text)
        else:
            label = speaker if speaker.endswith('>') else f'{speaker} >'
            console.print(Align.left(Padding(Text(f'{label} {text}'), (0, 2)), style=background))
        console.print()

    def clear(self):
        if self.footer:
            # The saved cursor is the transcript position before both the live reply and footer.
            print('\x1b8\r\x1b[J', end='', flush=True)
            self.footer = False
            self.drawn = False
        if self.drawn:
            print('\r\x1b[2K\x1b[J', end='', flush=True)
            self.drawn = False

    @staticmethod
    def size():
        try:
            size = os.get_terminal_size(sys.stdout.fileno())
        except OSError:
            size = os.terminal_size((80, 24))
        return os.terminal_size((size.columns or 80, size.lines or 24))

    def render(self, label):
        self.clear()
        size = self.size()
        self.drawn_size = size
        if self.status is not None and size.lines >= 4 and size.columns >= 12:
            self.render_footer(label, size)
            return
        width = max(8, size.columns // 2 - len(label) - 2)
        start = max(0, self.cursor - width + 2)
        visual = self.text[start:start + width].replace('\n', '↵').replace('\t', ' ')
        print(label + visual, end='', flush=True)
        if self.matches:
            for index, (candidate, _, *details) in enumerate(self.matches[:8]):
                display = candidate.rstrip()
                if details and len(display) + 1 < width:
                    display += ' ' + details[0][:width - len(display) - 1]
                print(f"\n{'›' if index == self.index else ' '} {display}", end='')
            print(f'\x1b[{min(8, len(self.matches))}A', end='')
        # Cursor position uses printable widths conservatively for common Chinese characters.
        from unicodedata import east_asian_width
        prefix = label + visual[:self.cursor - start]
        columns = sum(2 if east_asian_width(char) in {'W', 'F'} else 1 for char in prefix)
        print(f'\r\x1b[{columns}C', end='', flush=True)
        self.drawn = True

    def render_footer(self, label, size):
        columns, rows = size
        width = columns - 1
        label = set_cell_size(label, min(cell_len(label), width - 4))
        indent_width = cell_len(label)
        available = width - indent_width
        lines = []
        cursor_row, cursor_column = 0, indent_width + 1
        offset = 0
        for line in self.text.replace('\t', ' ').split('\n'):
            for part in chop_cells(line, available) or ['']:
                end = offset + len(part)
                if offset <= self.cursor <= end:
                    cursor_row = len(lines)
                    cursor_column = indent_width + cell_len(part[:self.cursor - offset]) + 1
                lines.append(part)
                offset = end
            offset += 1  # The underlying draft still contains the explicit newline.
        console, code, (background, _) = self.transcript_console(width)
        status_lines = []
        status_row = ''
        for field in self.status.split('  ·  '):
            combined = f'{status_row}  ·  {field}' if status_row else field
            if status_row and cell_len(combined) > width:
                status_lines.append(status_row)
                status_row = field
            else:
                status_row = combined
        status_lines.append(status_row)
        session_rows = bool(self.session_status)
        status_lines = status_lines[:min(4, rows - 2 - session_rows)]
        input_height = min(len(lines), rows // 2, rows - len(status_lines) - session_rows - 1)
        first_line = min(max(0, cursor_row - input_height + 1), len(lines) - input_height)
        hints = self.matches[:min(8, rows - len(status_lines) - input_height - session_rows - 1)]
        footer = []
        for index, (candidate, _, *details) in enumerate(hints):
            marker = '›' if index == self.index else ' '
            option = Text(f'{marker} {candidate.rstrip()}', style='bold' if index == self.index else '')
            if details:
                option.append('  ' + ' '.join(details), style='dim')
            footer.append(option)
        footer.extend(Text(line, style='dim') for line in status_lines)
        if self.keymap_offset is not None:
            height = rows - len(footer) - input_height - session_rows - 2
            if height > 0:
                footer.extend(self.keymap_lines(width, height))
        input_offset = len(footer)
        for index, line in enumerate(lines[first_line:first_line + input_height]):
            prefix = label if index == 0 else ' ' * indent_width
            footer.append(Text(prefix + line, style=background))
        if self.session_status:
            footer.append(Text(self.session_status, style='dim', overflow='ellipsis'))
        top = rows - len(footer) + 1
        preview = []
        if self.preview and top > 2:
            with console.capture() as capture:
                self.markdown(console, code, self.preview)
            preview = capture.get().rstrip().splitlines()
        if len(preview) > top - 2:
            preview = preview[-(top - 2):]
        # Allocate space before drawing, so only empty rows can enter scrollback during redraw.
        # The reply starts at the current transcript cursor and reaches the bottom only when it grows.
        reserve = len(preview) + len(footer)
        output = ['\r', '\n' * reserve, f'\x1b[{reserve}A', '\x1b7']
        output.extend(line + '\n' for line in preview)
        for row, line in enumerate(footer, top):
            with console.capture() as capture:
                line.truncate(width, pad=True)
                console.print(line, end='')
            output.append(f'\x1b[{row};1H\x1b[2K{capture.get()}')
        output.append(f'\x1b[{top + input_offset + cursor_row - first_line};{cursor_column}H')
        print(''.join(output), end='', flush=True)
        self.footer = True
        self.drawn = True

    def handle_keymap(self, key):
        if key is None:
            return False
        if not self.pasting and not self.text and key == ('text', '?'):
            self.clear()
            self.keymap_offset = None if self.keymap_offset is not None else 0
            return True
        if self.keymap_offset is None:
            return False
        self.clear()
        if key in ('up', 'down'):
            self.keymap_offset = max(0, self.keymap_offset + (1 if key == 'down' else -1))
            return True
        self.keymap_offset = None
        return key in ('escape', 'enter')

    def keymap_lines(self, width, height):
        groups = (
            ('输入与编辑', (
                ('Enter', '发送'), ('Ctrl+J', '换行'), ('Alt+Enter', '换行'),
                ('Tab', '填入补全'), ('Esc', '关闭补全'), ('Backspace', '向前删除'),
                ('Ctrl+U', '清空草稿'), ('Ctrl+K', '删除后文'),
                ('@', '引用文件'), ('$', '选择 Skill'),
            )),
            ('任务执行中', (
                ('Enter', '补充本轮'), ('Tab', '排到下轮'),
                ('Esc', '中断本轮'), ('Ctrl+G', '转入后台'),
            )),
            ('会话选择器', (
                ('Enter', '打开会话'), ('Esc', '返回'), ('Space', '预览会话'),
                ('Ctrl+V', '预览会话'), ('Ctrl+R', '重命名'), ('Ctrl+A', '项目范围'),
                ('Ctrl+G', '归档列表'), ('Ctrl+B', '分支筛选'), ('Ctrl+W', '工作树范围'),
            )),
            ('退出', (('Ctrl+C', '退出'), ('Ctrl+D', '空草稿退出'))),
        )
        sections = []
        for heading, bindings in groups:
            key_width = max(cell_len(shortcut) for shortcut, _ in bindings)
            section = [Text(heading, style='bold')]
            for shortcut, detail in bindings:
                padding = ' ' * (key_width - cell_len(shortcut) + 2)
                section.append(Text.assemble((shortcut, 'cyan'), padding, detail))
            sections.append(section)
        widths = [max(line.cell_len for line in section) for section in sections]
        gap = 2
        if sum(widths) + gap * (len(sections) - 1) <= width:
            lines = []
            for row in zip_longest(*sections, fillvalue=Text()):
                line = Text()
                for index, (cell, column_width) in enumerate(zip(row, widths)):
                    if index:
                        line.append(' ' * gap)
                    line.append_text(cell)
                    line.append(' ' * (column_width - cell.cell_len))
                lines.append(line)
        else:
            lines = [line for section in sections for line in [*section, Text()]]
            lines.pop()
        visible = height - 1
        offset = min(self.keymap_offset, max(0, len(lines) - visible))
        self.keymap_offset = offset
        title = Text.assemble(('快捷键', 'bold'), ('  ·  Esc 关闭', 'dim'))
        if 0 < visible < len(lines):
            title.append('  ·  可滚动', style='dim')
        return [title, *lines[offset:offset + visible]]

    def choose(self, label, options, selected):
        self.reset()
        with self.active():
            try:
                while True:
                    rows = self.size().lines
                    # The footer can reserve four status lines, one input line, and one transcript line.
                    visible = min(8, max(1, rows - (6 if self.status is not None else 1)))
                    start = max(0, selected - visible + 1)
                    self.matches = [(option, 0) for option in options[start:start + visible]]
                    self.index = selected - start
                    self.render(label)
                    while (key := self.key(1)) is None and self.drawn_size == self.size():
                        if self.on_idle is not None:
                            self.on_idle()
                        if not self.drawn:
                            break
                    if key == 'enter':
                        return selected
                    if key in ('escape', 'eof'):
                        return None
                    if key in ('up', 'down'):
                        selected = (selected + (-1 if key == 'up' else 1)) % len(options)
                    if key in ('paste_start', 'paste_end'):
                        self.edit(key)
            finally:
                self.clear()
                self.reset()

    def read_prompt(self, label, draft, candidates):
        self.command_input = True
        try:
            return self.read(label, draft, candidates)
        finally:
            self.command_input = False

    def read(self, label, draft, candidates, *, cancel_on_escape=False):
        if not self.available:
            return input(label)
        self.reset(draft)
        with self.active():
            try:
                while True:
                    if self.on_idle is not None:
                        self.on_idle()
                    if not self.pasting and self.text != self.dismissed:
                        matches = candidates(self.text)[:8]
                        if matches != self.matches:
                            self.clear()
                            self.matches, self.index = matches, 0
                    # Drain buffered paste bytes before redrawing the draft.
                    needs_redraw = not self.drawn or (self.status is not None and self.drawn_size != self.size())
                    if needs_redraw and not (self.pasting and self.waiting):
                        self.render(label)
                    key = self.key(1 if self.on_idle is not None or self.status is not None else None)
                    if key is None:
                        continue
                    if self.command_input and self.status is not None and self.handle_keymap(key):
                        continue
                    if key == 'escape' and cancel_on_escape and not self.pasting:
                        return None
                    if key == 'enter':
                        text = self.text
                        self.clear()
                        if self.command_input:
                            token = text.lstrip().split(maxsplit=1)[0] if text.strip() else ''
                            if not token or token.startswith('$') or (
                                token.startswith('/') and ('/' not in token[1:] or ':' in token)
                            ):
                                return text
                        if self.status is not None and text.strip():
                            self.message(label.rstrip(), text)
                        else:
                            print(label + text)
                        return text
                    self.clear()
                    self.edit(key)
            finally:
                self.clear()
