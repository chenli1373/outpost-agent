"""Terminal composer for interactive Runtime sessions."""

import base64
import codecs
import os
import re
import select
import subprocess
import sys
import termios
import tempfile
import tty
from contextlib import contextmanager
from datetime import datetime
from itertools import islice, zip_longest
from pathlib import Path
from textwrap import indent
from time import monotonic, sleep
from urllib.parse import unquote, urlparse

from rich.cells import cell_len, chop_cells, set_cell_size
from pygments.token import Comment, Keyword, Name, Number, Operator, String, Token
from rich.console import Console
from rich.markdown import BlockQuote, CodeBlock, Heading, ListElement, ListItem, Markdown, TableElement
from rich.segment import Segment, Segments
from rich.style import Style
from rich.syntax import ANSISyntaxTheme, Syntax
from rich.text import Text
from rich.theme import Theme


from . import navigation

_ESCAPE_KEYS = {b'\x1b[5~': 'page_up', b'\x1b[6~': 'page_down', b'\x1b[200~': 'paste_start', b'\x1b[201~': 'paste_end', b'\x1b[A': 'up',
                b'\x1b[B': 'down', b'\x1b[C': 'right', b'\x1b[D': 'left', b'\x1b[3~': 'delete',
                b'\x1b[1;3A': 'edit_queued', b'\x1b[1;2D': 'edit_queued',
                b'\x1b[I': 'focus_in', b'\x1b[O': 'focus_out',
                b'\x1b[27;6;86~': 'paste_text', b'\x1b[27;6;118~': 'paste_text',
                b'\x1b[27;5;86~': 'paste_image', b'\x1b[27;5;118~': 'paste_image',
                b'\x1b\n': 'alt_enter', b'\x1b\r': 'alt_enter'}
TERMINAL_CONTROLS = dict.fromkeys((set(range(32)) - {9, 10}) | set(range(127, 160)))

# CSI-u distinguishes Shift even when the legacy terminal code is Ctrl+V.
for code in (86, 118):
    for modifier, action in ((5, 'paste_image'), (6, 'paste_text')):
        for locks in (0, 64, 128, 192):
            for event in ('', ':1'):
                _ESCAPE_KEYS[f'\x1b[{code};{modifier + locks}{event}u'.encode()] = action
_ESCAPE_KEYS.update({b'\x1b[27u': 'escape', b'\x1b[13;2u': 'newline',
                     b'\x1b[13;3u': 'alt_enter', b'\x1b[106;5u': 'newline'})


_PASTE_ESCAPE_KEYS = {b'\x1b[201~': 'paste_end'}

_BACKGROUND_REPLY = re.compile(rb'\x1b\]11;rgb:([0-9a-fA-F]{2,4})/([0-9a-fA-F]{2,4})/([0-9a-fA-F]{2,4})(?:\x07|\x1b\\)')
# Codex selects Catppuccin Mocha or Latte based on the terminal background.
_MOCHA = '#f38ba8 #eba0ac #fab387 #f9e2af #a6e3a1 #94e2d5 #74c7ec #89b4fa #b4befe #cba6f7 #9399b2'
_LATTE = '#d20f39 #e64553 #fe640b #df8e1d #40a02b #179299 #209fb5 #1e66f5 #7287fd #8839ef #7c7f93'


_CLIPBOARD_TEXT_ERROR = '剪贴板里没有文字。粘贴图片请使用 Ctrl+V。'
_IMAGE_MIME_TYPES = {
    '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
    '.webp': 'image/webp', '.bmp': 'image/bmp',
}


_IMAGE_LIMIT = 10 * 1024 * 1024

# GTK reads both Wayland and X11 selections without opening a Tk window.
# Use the system interpreter for distro-provided PyGObject, isolated from the project.
_GTK_SELECTION = """
import sys
import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk, Gdk
clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
if sys.argv[1] == 'text':
    text = clipboard.wait_for_text()
    if text is None:
        text = '\\n'.join(clipboard.wait_for_uris() or ())
    sys.stdout.buffer.write(text.encode())
else:
    for mime in sys.argv[2:]:
        atom = Gdk.Atom.intern(mime, False)
        if clipboard.wait_is_target_available(atom):
            selection = clipboard.wait_for_contents(atom)
            if selection and selection.get_length() > 0:
                sys.stdout.buffer.write(mime.encode() + b'\\n' + selection.get_data())
                break
"""


def _gtk_clipboard(mode):
    if not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
        return None
    try:
        return subprocess.run(
            ('/usr/bin/python3', '-I', '-c', _GTK_SELECTION, mode, *dict.fromkeys(_IMAGE_MIME_TYPES.values())),
            check=True, capture_output=True, timeout=2,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None


_CLIPBOARD_TK_SCRIPT = r"""
import base64
import sys
import tkinter as tk

mode = sys.argv[1]
root = tk.Tk()
root.withdraw()
try:
    if mode == "text":
        value = root.clipboard_get()
        sys.stdout.write(base64.b64encode(value.encode("utf-8")).decode("ascii"))
    else:
        targets = str(root.tk.call("selection", "get", "-selection", "CLIPBOARD", "-type", "TARGETS"))
        for mime in ("image/png", "image/jpeg", "image/webp", "image/bmp"):
            if mime not in targets.split():
                continue
            encoded = root.tk.call("selection", "get", "-selection", "CLIPBOARD", "-type", mime)
            data = bytes(int(token, 16) for token in str(encoded).split() if token.startswith("0x"))
            if data:
                sys.stdout.write(mime + "\n" + base64.b64encode(data).decode("ascii"))
                break
finally:
    root.destroy()
"""


def _tk_clipboard(mode):
    try:
        import tkinter  # noqa: F401
    except Exception:
        return None
    try:
        result = subprocess.run(
            (sys.executable, "-c", _CLIPBOARD_TK_SCRIPT, mode),
            check=True,
            capture_output=True,
            timeout=1,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout


def _clipboard_text():
    native = _gtk_clipboard('text')
    if native is not None:
        return native.decode(errors='replace') or None
    result = _tk_clipboard("text")
    if result:
        try:
            return base64.b64decode(result).decode("utf-8", errors="replace")
        except (ValueError, UnicodeDecodeError):
            pass
    for command in (('wl-paste', '--no-newline', '--type', 'text'),
                    ('xclip', '-selection', 'clipboard', '-o'),
                    ('xclip', '-selection', 'clipboard', '-t', 'text/uri-list', '-o')):
        try:
            result = subprocess.run(command, check=True, capture_output=True, timeout=1)
        except (OSError, subprocess.SubprocessError):
            continue
        try:
            return result.stdout.decode('utf-8')
        except UnicodeDecodeError:
            continue
    return None


def _clipboard_image():
    native = _gtk_clipboard('image')
    if native:
        mime, _, data = native.partition(b'\n')
        if data and mime.decode('ascii', errors='replace') in _IMAGE_MIME_TYPES.values():
            return _save_clipboard_image(data, mime.decode('ascii'))
    result = _tk_clipboard("image") if native is None else None
    if result:
        try:
            mime, encoded = result.split(b"\n", 1)
            data = base64.b64decode(encoded)
            if data:
                return _save_clipboard_image(data, mime.decode("ascii"))
        except (ValueError, UnicodeDecodeError):
            pass

    for command in (("wl-paste", "--type", "image/png"),
                    ("wl-paste", "--type", "image/jpeg"),
                    ("wl-paste", "--type", "image/webp"),
                    ("wl-paste", "--type", "image/bmp"),
                    ("xclip", "-selection", "clipboard", "-t", "image/png", "-o"),
                    ("xclip", "-selection", "clipboard", "-t", "image/jpeg", "-o"),
                    ("xclip", "-selection", "clipboard", "-t", "image/webp", "-o"),
                    ("xclip", "-selection", "clipboard", "-t", "image/bmp", "-o")):
        try:
            result = subprocess.run(command, check=True, capture_output=True, timeout=1)
        except (OSError, subprocess.SubprocessError):
            continue
        if result.stdout:
            return _save_clipboard_image(result.stdout, command[2] if command[0] == "wl-paste" else command[4])
    return None


def _image_path_from_uri(text):
    values = [item.strip() for item in text.splitlines() if item.strip()]
    if values and values[0] in ('copy', 'cut'):
        values.pop(0)
    if len(values) != 1 or not values[0].lower().startswith('file://'):
        return None
    try:
        parsed = urlparse(values[0])
    except ValueError:
        return None
    if parsed.netloc not in {'', 'localhost'}:
        return None
    path = Path(unquote(parsed.path))
    return path if path.suffix.lower() in _IMAGE_MIME_TYPES else None


def _clipboard_image_uri():
    text = _clipboard_text()
    path = _image_path_from_uri(text) if text else None
    if path is not None:
        try:
            if not path.is_file():
                return None
            with path.open('rb') as image:
                data = image.read(_IMAGE_LIMIT + 1)
        except (OSError, ValueError):
            return None
        if data:
            return _save_clipboard_image(data, _IMAGE_MIME_TYPES[path.suffix.lower()])
    return None


def _save_clipboard_image(data, mime):
    if len(data) > _IMAGE_LIMIT:
        raise OverflowError('每张图片最多 10 MiB，请缩小图片后再粘贴。')
    suffix = mime.rsplit('/', 1)[-1].replace('jpeg', 'jpg')
    directory = Path(tempfile.mkdtemp(prefix='outpost-clipboard-'))
    path = directory / f'pasted.{suffix}'
    path.write_bytes(data)
    return path


def print_terminal_block(text, *, flush=False, error=False):
    block = indent(text.strip('\n'), '  ')
    if error and sys.stdout.isatty() and 'NO_COLOR' not in os.environ:
        block = '\x1b[31m' + block + '\x1b[39m'
    print(block, end='\n\n', flush=flush)


class TranscriptHeading(Heading):
    def __rich_console__(self, console, options):
        text = self.text.copy()
        text.stylize(self.style_name)
        yield text


class TranscriptCodeBlock(CodeBlock):
    @classmethod
    def create(cls, markdown, token):
        language = re.split(r'[,\s]', token.info.strip(), maxsplit=1)[0]
        return cls(language or 'text', markdown.code_theme)

    def __rich_console__(self, console, options):
        yield Syntax(str(self.text).removesuffix('\n'), self.lexer_name, theme=self.theme, word_wrap=True)


class TranscriptQuote(BlockQuote):
    def __rich_console__(self, console, options):
        inner_options = options.update_width(max(1, options.max_width - 2))
        for line in console.render_lines(self.elements, inner_options, pad=False):
            yield Segment('> ')
            yield from line
            yield Segment.line()


class TranscriptListItem(ListItem):
    def render_bullet(self, console, options):
        yield from self.render_item(console, options, '• ', 'markdown.item.bullet')

    def render_number(self, console, options, number, last_number):
        yield from self.render_item(console, options, f'{number}. ', 'markdown.item.number')

    def render_item(self, console, options, marker, style):
        width = len(marker)
        inner_options = options.update_width(max(1, options.max_width - width))
        for index, line in enumerate(console.render_lines(self.elements, inner_options, pad=False)):
            yield Segment(' ' * width) if index else Segment(marker, console.get_style(style))
            yield from line
            yield Segment.line()


class TranscriptList(ListElement):
    def __rich_console__(self, console, options):
        start = self.list_start if self.list_start is not None else 1
        for index, item in enumerate(self.items):
            if index:
                yield Segment.line()
            if self.list_type == 'bullet_list_open':
                yield from item.render_bullet(console, options)
            else:
                yield from item.render_number(console, options, start + index, start + len(self.items))


class TranscriptTable(TableElement):
    def __rich_console__(self, console, options):
        for table in super().__rich_console__(console, options):
            table.leading = 1
            for column in table.columns:
                column.overflow = 'fold'
            yield table


class TranscriptMarkdown(Markdown):
    elements = {
        **Markdown.elements,
        'heading_open': TranscriptHeading,
        'fence': TranscriptCodeBlock,
        'code_block': TranscriptCodeBlock,
        'blockquote_open': TranscriptQuote,
        'list_item_open': TranscriptListItem,
        'bullet_list_open': TranscriptList,
        'ordered_list_open': TranscriptList,
        'table_open': TranscriptTable,
    }


def outpost_version():
    import tomllib

    try:
        with (Path(__file__).resolve().parents[4] / 'pyproject.toml').open('rb') as project:
            return tomllib.load(project)['project']['version']
    except (OSError, ValueError, KeyError):
        return None


def transcript_theme(light, selection):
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
        'chat.metrics': '#4f647e' if light else '#a8b9d1',
        'cli.selection': selection,
        'cli.report.tab': 'bold #000000 on #dcdcdc' if light else 'bold #ffffff on #4c4c4c',
        'cli.report.mark': '#1c64c8' if light else '#63a8f8',
        'cli.report.key': 'bold #262626' if light else 'bold',
        'cli.command.selection': 'bold #183d66 on #e1edf9' if light else 'bold #e7f2ff on #294565',
        'cli.status.model': '#08777d' if light else teal,
        'cli.status.directory': '#337327' if light else green,
        'cli.status.session': mauve,
        'cli.status.secondary': '#666666' if light else '#a6a6a6',
        # Semantic colors make the first footer field scannable without changing its wording.
        'cli.status.active': '#1c64c8' if light else '#63a8f8',
        'cli.status.waiting': '#9a6700' if light else '#f9e2af',
        'cli.status.success': '#237a3b' if light else '#a6e3a1',
        'cli.status.failure': '#b30c31' if light else '#f38ba8',
        'cli.accent': '#2357a0' if light else '#a6c8ff',
        'cli.heading': 'bold #2357a0' if light else 'bold #a6c8ff',
        'cli.error': 'bold #b30c31' if light else 'bold #f38ba8',
    })
    code = ANSISyntaxTheme({Token: Style(), Comment: Style(color=muted, italic=True),
                          Keyword: Style(color=mauve), Name.Function: Style(color=blue),
                          Name.Builtin: Style(color=red), Name.Class: Style(color=yellow),
                          String: Style(color=green), Number: Style(color=peach), Operator: Style(color=teal)})
    return markdown, code


def session_picker_lines(sessions, selected, start, width, height, *, directory_label, title, scope,
                         search=None, notice='', worktrees=False, git_branch=False):
    def clean(value):
        return ' '.join(value.translate(TERMINAL_CONTROLS).split())

    def entries(first):
        previous = None
        for index in range(first, len(sessions)):
            item = sessions[index]
            directory = directory_label(item)
            if directory != previous or index == first:
                if index > first and comfortable:
                    yield index, Text('')
                label = clean(directory or '未记录目录')
                if label.startswith('/') and cell_len(label) > width - 2:
                    label = '…/' + label.rstrip('/').rsplit('/', 1)[-1]
                yield index, Text('  ' + label, style='cli.heading')
            previous = directory
            focused = index == selected
            headline = Text('  › ' if focused else '    ', style='cli.command.selection' if focused else '')
            identifier = str(item['session_id'])
            status = {'completed': '已完成', 'running': '运行中', 'paused': '已暂停', 'cancelled': '已取消',
                      'failed': '失败', 'awaiting_user': '待确认', 'interrupted': '已中断',
                      'blocked': '受阻', 'context_limit': '上下文超限', 'output_limit': '输出达上限',
                      'iteration_limit': '回合达上限', 'completed_chat': ''}.get(item['status'], item['status'])
            if identifier in ('daily', 'hub') or identifier.startswith(('daily-chat:', 'proactive-chat:')):
                identifier, status = '', ''
            else:
                identifier = '#' + identifier
            stamp = item.get('updated_at')
            stamp = datetime.fromisoformat(stamp).astimezone().strftime('%Y-%m-%d %H:%M') if stamp else ''
            meta = ' · '.join(filter(None, (identifier, status, '后台' if item.get('chat_detached') else '', stamp)))
            title_text = Text(clean(item['title']) or '未命名会话', style='bold' if focused else '')
            if not comfortable:
                compact_meta = ' · '.join(filter(None, (identifier, stamp[5:], status)))
                if cell_len(compact_meta) > width // 2:
                    compact_meta = identifier or stamp[5:]
                title_width = width - headline.cell_len - cell_len(compact_meta) - 2
                if compact_meta and title_width >= 8:
                    title_text.truncate(title_width, overflow='ellipsis', pad=True)
                    title_text.append('  ' + compact_meta, style='not bold' if focused else 'dim')
            headline.append_text(title_text)
            if focused:
                headline.truncate(width, overflow='ellipsis', pad=True)
            yield index, headline
            if comfortable:
                yield index, Text('    ' + clean(meta), style='dim')

    comfortable = height >= 16 and width >= 46
    title_line = Text(f'  {title}  ', style='bold').append(
        f'{selected + 1 if sessions else 0}/{len(sessions)}', style='dim')
    header = [title_line]
    if height >= 6:
        filters = Text('  ' + scope, style='cli.accent')
        filters.append('    / 搜索' + ('  ' + clean(search) if search else ''), style='dim')
        header.append(filters)
    exit_label = '清除搜索' if search else '关闭列表'
    hint_parts = [('↑↓', '选择'), ('Enter', '打开'), ('Esc', exit_label)]
    if width >= 45:
        hint_parts.insert(2, ('空格', '预览'))
    hints = Text('  ')
    for key, action in hint_parts:
        if hints.plain != '  ':
            hints.append('   ' if width >= 45 else ' ')
        hints.append(key, style='cli.heading').append(' ' + action)
    footer = [hints] if height >= 3 else []
    if height >= 9:
        controls = '  Ctrl+A 范围   Ctrl+G 归档   Ctrl+R 重命名'
        if worktrees:
            controls += '   Ctrl+W 工作树'
        if git_branch:
            controls += '   Ctrl+B 分支'
        footer.insert(0, Text('  ' + clean(notice) if notice else controls, style='dim'))
    elif notice and height >= 6:
        header[-1] = Text('  ' + clean(notice), style='dim')
    if comfortable:
        header.append(Text(''))
        footer.insert(0, Text(''))
    capacity = max(1, height - len(header) - len(footer))
    visible = []
    if sessions:
        start = max(0, selected - capacity + 1, min(start, selected))
        while True:
            visible = list(islice(entries(start), capacity))
            selected_rows = sum(index == selected for index, _ in visible)
            heading_rows = int(start == selected or directory_label(sessions[selected - 1]) != directory_label(sessions[selected]))
            group_gap = int(comfortable and heading_rows and start != selected)
            needed = 1 + int(comfortable) + heading_rows + group_gap
            if start == selected or selected_rows >= needed:
                break
            start += 1
    body = [line for _, line in visible] or [Text('  没有匹配的会话。', style='dim')]
    if capacity == 1 and sessions:
        body = [list(islice(entries(selected), 2))[-1][1]]
    body.extend(Text('') for _ in range(capacity - len(body)))
    lines = (header + body + footer)[:height]
    for line in lines:
        line.truncate(width, overflow='ellipsis')
    return lines, start


class Composer:
    def __init__(self):
        self.history = []
        self.waiting = b''
        self.decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        self._draft: list[str | Path] = []
        self.cursor = 0
        self.pasting = False
        self.paste_buffer = ''
        self.index = 0
        self.history_index = 0
        self.history_draft: list[str | Path] = []
        self.matches = []
        self.dismissed = None
        self.drawn = False
        self.on_idle = None
        self.track_focus = False
        self.focused = True
        self.on_focus = None
        self.open_proactive_draft = None
        self.status = None
        self.session_status = ''
        self.quick_navigation = False
        self.location = ''
        self.recent = []
        self.badge = ''
        self.header_key = None
        self.header_rows = 0
        self.activity = ''
        self.queued_messages = ()
        self.pending_steers = ()
        self.command_input = False
        self.wechat_connect_shortcut = False
        self.input_notice = ''
        self.footer = False
        self.footer_frame = None
        self.draft_dirty = False
        self.preview = ''
        self.active_tools = {}
        self.background = None
        self.palette_checked = False
        self.palette = None
        self.drawn_size = None
        self.keymap_offset = None
        self.skill_picker = False
        self.approval_url = ''
        self.approval_search = False
        self.approval_choice = False
        self.approval_once = False
        self.approval_local = False

    @property
    def available(self):
        return sys.stdin.isatty() and sys.stdout.isatty()

    @property
    def text(self):
        return ''.join(part for part in self._draft if isinstance(part, str))

    @property
    def pasted_images(self):
        return [part for part in self._draft if isinstance(part, Path)]

    def reset(self, text=''):
        self.pasting = False
        self.draft_dirty = True
        self._draft = list(text)
        self.cursor = len(text)
        self.index = 0
        self.history_index = len(self.history)
        self.history_draft = self._draft.copy()
        self.matches = []
        self.dismissed = None
        self.keymap_offset = None
        self.input_notice = ''
        self.paste_buffer = ''

    def snapshot(self):
        return tuple(self._draft) if self.pasted_images else self.text

    def edit_pending(self, key):
        # Streaming queues and live steering accept text only. Never strip attachments.
        if self.input_notice:
            self.draft_dirty = True
            self.input_notice = ''
        if key in ('paste_image', 'paste_text'):
            self.paste_clipboard(image=key == 'paste_image')
            return True
        if self.pasted_images and key in ('enter', 'tab', 'edit_queued', 'up'):
            self.input_notice = '图片已保留，等本轮结束后按 Enter 发送。'
            self.draft_dirty = True
            return True
        return False

    def paste_clipboard(self, *, image):
        self.draft_dirty = True
        self.input_notice = ''
        if image:
            if len(self.pasted_images) >= 4:
                self.input_notice = '每条消息最多附加 4 张图片，请先删除一张。'
                return False
            try:
                path = _clipboard_image() or _clipboard_image_uri()
            except OverflowError as error:
                self.input_notice = str(error)
                return False
            except OSError:
                self.input_notice = '图片保存失败，请检查临时目录的权限和空间。'
                return False
            if path is None:
                self.input_notice = '剪贴板里没有图片。粘贴文字请使用 Ctrl+Shift+V。'
                return False
            self._draft.insert(self.cursor, path)
            self.cursor += 1
            return True
        text = _clipboard_text()
        if not text or _image_path_from_uri(text) is not None:
            self.input_notice = _CLIPBOARD_TEXT_ERROR
            return False
        self.edit(('text', text.replace('\r\n', '\n').replace('\r', '\n')))
        return True

    def display_draft(self):
        parts = []
        spans = []
        offset = cursor = 0
        for index, part in enumerate(self._draft):
            if isinstance(part, Path):
                if parts and not parts[-1][-1].isspace():
                    parts.append(' ')
                    offset += 1
                label = f'[Image #{len(spans) + 1}]'
                spans.append((offset, offset + len(label)))
                display = label
            else:
                if index and isinstance(self._draft[index - 1], Path) and not part.isspace():
                    parts.append(' ')
                    offset += 1
                display = part
            if index == self.cursor:
                cursor = offset
            parts.append(display)
            offset += len(display)
        if self._draft and isinstance(self._draft[-1], Path):
            parts.append(' ')
            offset += 1
        if self.cursor == len(self._draft):
            cursor = offset
        draft = Text(''.join(parts))
        for start, end in spans:
            draft.stylize('cyan', start, end)
        return draft, cursor

    @contextmanager
    def temporary_block(self, text):
        """Show a transient prompt without nesting the terminal's alternate screen."""
        if not os.environ.get('OUTPOST_CLI_FULLSCREEN'):
            with self.alternate_screen():
                print(text, end='', flush=True)
                yield
            return
        size = self.size()
        rows = sum(max(1, (cell_len(line) + size.columns - 1) // size.columns)
                   for line in text.splitlines())
        try:
            print(text, end='', flush=True)
            yield
        finally:
            if self.size() != size:
                # Reflow invalidates the original row count.
                print('\x1b[2J\x1b[H', end='', flush=True)
                self.header_key = None
            else:
                print(f'\r\x1b[{rows}A\x1b[J', end='', flush=True)

    @contextmanager
    def alternate_screen(self):
        self.clear()
        print('\x1b[?1049h\x1b[2J\x1b[H', end='', flush=True)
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
        enhanced = self.status is not None and os.environ.get('TERM') != 'dumb'
        tty.setcbreak(fd, termios.TCSANOW)
        try:
            # Keep Enter (CR) distinct from Ctrl+J (LF) in cbreak mode.
            active = termios.tcgetattr(fd)
            active[0] &= ~(termios.ICRNL | termios.INLCR | termios.IGNCR)
            termios.tcsetattr(fd, termios.TCSANOW, active)
            if self.status is not None and not self.palette_checked:
                self.read_background(fd)
            # Leave mouse events with the terminal for native scrollback and text selection.
            print(('\x1b[>1u' if enhanced else '') + '\x1b[?2004h' + ('\x1b[?1004h' if self.track_focus else ''),
                  end='', flush=True)
            yield
        finally:
            print(('\x1b[?1004l' if self.track_focus else '') + '\x1b[?2004l' + ('\x1b[<u' if enhanced else ''),
                  end='', flush=True)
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
            while (self.waiting not in escape_keys and any(seq.startswith(self.waiting) for seq in escape_keys)
                   and select.select([fd], [], [], 0.035)[0]):
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                self.waiting += chunk
            for seq, name in escape_keys.items():
                if self.waiting.startswith(seq):
                    self.waiting = self.waiting[len(seq):]
                    if name in ('focus_in', 'focus_out'):
                        self.focused = name == 'focus_in'
                        if self.on_focus is not None:
                            self.on_focus()
                        return None
                    return name
            if not self.pasting:
                self.waiting = self.waiting[1:]
                return 'escape'
        if self.pasting:
            # Decode a whole chunk while leaving the next escape for the delimiter parser.
            end = self.waiting.find(b'\x1b', 1)
            end = len(self.waiting) if end == -1 else end
            chunk, self.waiting = self.waiting[:end], self.waiting[end:]
            return ('text', self.decoder.decode(chunk))
        byte = self.waiting[:1]
        self.waiting = self.waiting[1:]
        special = {b'\n': 'newline', b'\r': 'enter', b'\t': 'tab', b'\x7f': 'backspace',
                   b'\x04': 'eof', b'\x0f': 'open_proactive', b'\x07': 'detach', b'\x12': 'rename', b'\x15': 'clear', b'\x0b': 'clear_tail',
                   b'\x01': 'all_projects', b'\x02': 'current_branch', b'\x16': 'paste_image', b'\x14': 'paste_text', b'\x17': 'all_worktrees'}
        return special.get(byte) or ('text', self.decoder.decode(byte))

    def edit(self, key):
        self.draft_dirty = True
        if self.pasting and isinstance(key, tuple):
            self.paste_buffer += key[1]
            return
        if key == 'paste_start':
            self.pasting = True
            self.paste_buffer = ''
        elif key == 'paste_end':
            self.pasting = False
            self._finish_bracketed_paste()
        elif key == 'escape' and self.matches:
            self.dismissed = self.text
            self.matches = []
        elif key in ('up', 'down') and self.matches:
            self.index = (self.index + (-1 if key == 'up' else 1)) % len(self.matches)
        elif key == 'tab' and self.matches:
            completed, cursor = self.matches[self.index][:2]
            # The completion API returns plain text. Preserve the unchanged prefix and its images.
            unchanged = len(os.path.commonprefix((self.text, completed)))
            text_positions = [index for index, part in enumerate(self._draft) if isinstance(part, str)]
            split = text_positions[unchanged] if unchanged < len(text_positions) else len(self._draft)
            attachments = [part for part in self._draft[split:] if isinstance(part, Path)]
            self._draft[split:] = [*completed[unchanged:], *attachments]
            self.cursor = (text_positions[cursor] if cursor < unchanged else split + cursor - unchanged)
            self.dismissed = None if completed == '/wechat ' else completed
            self.matches = []
        elif key in ('up', 'down'):
            if self.history_index == len(self.history):
                self.history_draft = self._draft.copy()
            self.history_index = min(len(self.history), max(0, self.history_index + (-1 if key == 'up' else 1)))
            self._draft = (self.history_draft.copy() if self.history_index == len(self.history)
                           else list(self.history[self.history_index]))
            self.cursor = len(self._draft)
        elif key in ('left', 'right'):
            self.cursor = min(len(self._draft), max(0, self.cursor + (-1 if key == 'left' else 1)))
        elif key == 'backspace' and self.cursor:
            self.cursor -= 1
            del self._draft[self.cursor]
        elif key == 'delete' and self.cursor < len(self._draft):
            del self._draft[self.cursor]
        elif key == 'clear':
            self._draft.clear()
            self.cursor = 0
        elif key == 'clear_tail':
            del self._draft[self.cursor:]
        elif key in ('newline', 'alt_enter') or isinstance(key, tuple):
            chars = key[1] if isinstance(key, tuple) else '\n'
            chars = [char for char in chars if char.isprintable() or char in '\n\t']
            self._draft[self.cursor:self.cursor] = chars
            self.cursor += len(chars)
        elif key == 'eof' and not self._draft:
            raise EOFError

    def _finish_bracketed_paste(self):
        # Terminal-native text paste can deliver an image as a file URI.
        if _image_path_from_uri(self.paste_buffer) is not None:
            self.input_notice = _CLIPBOARD_TEXT_ERROR
        elif self.paste_buffer:
            self.edit(('text', self.paste_buffer.replace('\r\n', '\n').replace('\r', '\n')))
        self.paste_buffer = ''

    def probe_background(self):
        """在首次绘制历史消息前安全读取终端背景，避免回显控制序列。"""
        if not self.available or self.palette_checked:
            return
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
        try:
            # OSC 11 的响应会从 stdin 返回；必须先关闭 canonical/echo，
            # 否则响应内容会被终端当作普通输入回显到历史消息区域。
            tty.setcbreak(fd, termios.TCSANOW)
            active = termios.tcgetattr(fd)
            active[0] &= ~(termios.ICRNL | termios.INLCR | termios.IGNCR)
            termios.tcsetattr(fd, termios.TCSANOW, active)
            self.read_background(fd)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)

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
                shade = tuple(int(value + (foreground - value) * alpha) for value in background)
                fills.append(Style(bgcolor='#%02x%02x%02x' % shade))
            self.palette = transcript_theme(light, fills[1]), fills
        (theme, code), fills = self.palette
        return Console(file=sys.stdout, width=width, theme=theme, safe_box=True), code, fills

    def markdown(self, console, code, text):
        if not text.strip():
            return
        markdown = TranscriptMarkdown(text, code_theme=code, hyperlinks=False)
        options = console.options.update_width(max(1, console.width - 3))
        lines = console.render_lines(markdown, options, pad=False)
        segments = []
        for index, line in enumerate(lines):
            prefix = Segment('• ', Style(dim=True)) if index == 0 else Segment('  ')
            segments.extend((prefix, *line, Segment.line()))
        console.print(Segments(segments), crop=False, end='')

    def remember_line(self, speaker, text):
        self.recent = self.recent[-3:] + [(speaker, navigation.clean(text[:500]))]

    def message(self, speaker, text, *, markdown=False, image_count=0):
        # 首次绘制历史消息前读取真实背景；probe_background 会临时关闭输入回显，
        # 避免 OSC 11 响应被当作普通文字显示。
        self.probe_background()
        console, code, (_, background) = self.transcript_console(self.size().columns)
        self.remember_line('Outpost' if markdown else '你', text)
        if markdown:
            self.markdown(console, code, text)
        else:
            options = console.options.update_width(max(1, console.width - 3))
            content = Text(tab_size=4)
            for number in range(1, image_count + 1):
                if content:
                    content.append(' ')
                content.append(f'[Image #{number}]', style='cyan')
            if content and text:
                content.append(' ')
            content.append(text)
            lines = content.wrap(console, options.max_width)
            console.print(Text(' ' * console.width, style=background), crop=False)
            for index, line in enumerate(lines):
                prompt = Text('› ' if index == 0 else '  ', style=background)
                if index == 0:
                    prompt.stylize('bold', 0, 2)
                prompt.append_text(line)
                prompt.pad_right(console.width - prompt.cell_len)
                console.print(prompt, crop=False)
            console.print(Text(' ' * console.width, style=background), crop=False)
        console.print()

    @staticmethod
    def tool_header(name, status, detail='', summary=''):
        if name == 'web_fetch':
            running, done, failed = '正在读取网页', '读取网页', '网页读取失败'
        elif name == 'web_search':
            running, done, failed = '正在搜索资料', '搜索资料', '资料搜索失败'
        elif name == 'bash':
            running, done, failed = '正在运行', '已运行', '运行失败'
            detail = detail or name
        else:
            running, done, failed = f'正在运行 {name}', f'运行 {name}', f'{name} 运行失败'

        if status == '检查中':
            action, style = running, 'dim'
        elif status == '完成':
            action, style = done, 'dim'
        else:
            action, style = failed, 'red'
        targets = [line for line in detail.splitlines() if line]
        if name == 'web_fetch' and len(targets) > 1:
            action += f'（{len(targets)} 个）'
        header = Text(action, style=style)
        if targets:
            header.append(' ' + ' · '.join(targets), style='dim')
        if summary:
            header.append(' · ' + summary, style='dim')
        return header

    def tool_result(self, name, status, summary='', detail=''):
        console, _, _ = self.transcript_console(self.size().columns)
        header = self.tool_header(name, status, detail, summary)
        if name == 'web_fetch':
            console.print(header, overflow='fold')
        else:
            header.truncate(console.width, overflow='ellipsis')
            console.print(header)

    def clear(self):
        self.footer_frame = None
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

    def welcome(self, directory):
        width = self.size().columns - 1
        if not sys.stdout.isatty() or width < 16 or self.size().lines < 6:
            return
        console, _, _ = self.transcript_console(width)
        model = self.session_status.split(' · ', 1)[0].removesuffix(' 思考未知')
        lines = navigation.heading(width, self.size().lines, outpost_version(), self.location, model, directory, self.badge)
        with console.capture() as capture:
            console.print(*lines, Text('─' * width, style='dim'), sep='\n', no_wrap=True, overflow='ellipsis')
        header = capture.get().rstrip('\n')
        header_rows = header.count('\n') + 1
        # ``welcome`` used to print at the current transcript cursor, which
        # placed the workbench identity below the conversation. Insert the
        # shell header at the top and restore the cursor afterward so history
        # remains below it instead of being mistaken for another message.
        old_rows = self.header_rows
        delta = header_rows - old_rows
        sequence = ['\x1b7', '\x1b[H']
        if old_rows:
            sequence.append(f'\x1b[{old_rows}M')
        sequence.append(f'\x1b[{header_rows}L')
        sequence.append(header)
        sequence.append('\x1b8')
        if delta > 0:
            sequence.append(f'\x1b[{delta}B')
        elif delta < 0:
            sequence.append(f'\x1b[{-delta}A')
        print(''.join(sequence), end='', flush=True)
        self.header_rows = header_rows

    def skill_popup_lines(self, width, height):
        if height < 1:
            return []
        if not self.matches:
            rows = [Text('  no matches', 'dim')]
        else:
            # Codex reserves separate rows for overflow above and below the visible skills.
            overflow = height >= 4
            count = min(8, len(self.matches), max(1, height - (3 if overflow else 1)))
            start = max(0, self.index - count + 1)
            # Headers take space, but never participate in keyboard navigation.
            budget = max(1, height - (3 if overflow else 1))
            def window_size(items):
                groups = [item[3] if len(item) > 3 else '' for item in items]
                return len(items) + sum(bool(g) and g != prev for g, prev in zip(groups, [''] + groups))

            visible = self.matches[start:start + count]
            while len(visible) > 1 and window_size(visible) > budget:
                if start + len(visible) - 1 > self.index:
                    visible.pop()
                else:
                    visible.pop(0)
                    start += 1
            count = len(visible)
            names = [item[0][1:].rstrip() for item in visible]
            name_width = min(max(map(cell_len, names)), max(1, width * 7 // 10 - 4))
            rows = [Text('↑' if start else '')] if overflow and len(self.matches) > count else []
            previous_group = ''
            for index, (name, (_, _, description, *origin)) in enumerate(zip(names, visible), start):
                group = origin[0] if origin else ''
                if group and group != previous_group and budget > 1:
                    header = Text('  ' + group, 'bold dim')
                    header.truncate(width, overflow='ellipsis')
                    rows.append(header)
                previous_group = group
                chosen = index == self.index
                row = Text('› ' if chosen else '  ', 'cli.command.selection' if chosen else '')
                name_text = Text(name)
                name_text.truncate(name_width, overflow='ellipsis')
                row.append(name_text)
                if width - name_width >= 10:
                    row.append(' ' * (name_width - name_text.cell_len + 2))
                    row.append(description if group else '[Skill]' + (' ' + description if description else ''),
                               'not bold' if chosen else 'dim')
                row.truncate(width, overflow='ellipsis', pad=chosen)
                rows.append(row)
            if overflow and len(self.matches) > count:
                rows.append(Text('↓' if start + count < len(self.matches) else ''))
        if len(rows) < height:
            rows.append(Text.assemble('  ', ('enter', 'cli.report.key'), (' insert · ', 'dim'),
                                      ('esc', 'cli.report.key'), (' close', 'dim')))
        return rows

    def choose_skill(self, skills):
        def candidates(text):
            query = text.removeprefix('$').casefold()
            return [(f'${alias} ', len(alias) + 2, description, *origin) for alias, description, *origin in skills
                    if query in alias.casefold() or any(query in group.casefold() for group in origin)]

        self.skill_picker = True
        try:
            return self.read('› ', '$', candidates, cancel_on_escape=True)
        finally:
            self.skill_picker = False

    def completion_lines(self, width, height):
        if self.skill_picker:
            return self.skill_popup_lines(width, height)
        limit = min(10, height)
        hint = limit >= 4 and len(self.matches) > limit
        count = min(limit - hint, len(self.matches))
        if count < 1:
            return []
        start = max(0, self.index - count + 1)
        visible = self.matches[start:start + count]
        longest = max(cell_len(item[0].rstrip()) for item in visible)
        lines = []
        for index, (candidate, _, *details) in enumerate(visible, start):
            chosen = index == self.index
            name = candidate.rstrip()
            style = ''
            if chosen:
                style = 'cli.command.selection' if self.text.startswith(('/', '$')) else 'reverse bold'
            row = Text('› ' if chosen else '  ', style=style)
            row.append(name)
            if details:
                row.append(' ' * (longest - cell_len(name) + 2))
                row.append(' '.join(details), style='not bold' if chosen else 'dim')
            row.truncate(width, overflow='ellipsis', pad=chosen)
            lines.append(row)
        if hint:
            arrows = ('↑' if start else '') + ('↓' if start + count < len(self.matches) else '')
            lines.append(Text(f'  {arrows}  {self.index + 1} / {len(self.matches)}    Tab 补全  Esc 收起',
                              style='dim', no_wrap=True, overflow='ellipsis'))
        return lines

    def render(self, label):
        size = self.size()
        self.draft_dirty = False
        if self.status is not None and size.lines >= 4 and size.columns >= 12 and not self.approval_url:
            if not self.footer and self.drawn:
                self.clear()
            self.drawn_size = size
            self.render_footer(label, size)
            return
        self.clear()
        self.drawn_size = size
        if self.approval_url:
            targets = self.approval_url.splitlines()
            if self.approval_local:
                self.render_choices(size, '等待授权 · 允许这次项目操作？',
                                    ['仅允许本次', '拒绝'], int(not self.approval_choice),
                                    details=targets, hint='↑↓ 选择 · Enter 确认 · Esc 拒绝', numbered=True)
                return
            title = '允许搜索以下关键词？' if self.approval_search else f'允许读取 {len(targets)} 个公开网页？'
            self.render_choices(
                size, f'等待授权 · {title}',
                ['同意本任务联网 30 分钟', '拒绝'], int(not self.approval_choice),
                details=[*targets, '同意后，本任务可使用 DeepSeek 搜索和读取公开网页。'],
                hint=('O 仅允许这一次 · ' if self.approval_once else '') + '↑↓ 选择 · Enter 确认 · Esc 拒绝', numbered=True,
            )
            return
        width = max(8, size.columns // 2 - len(label) - 2)
        draft, cursor = self.display_draft()
        start = max(0, cursor - width + 2)
        visual = draft[start:start + width]
        visual.plain = visual.plain.replace('\n', '↵').replace('\t', ' ')
        if self.input_notice:
            print_terminal_block(self.input_notice, flush=True, error=True)
        console, _, _ = self.transcript_console(max(size.columns - 1, 1))
        console.print(Text(label).append(visual), end='', crop=False)
        sys.stdout.flush()
        if self.matches and self.text.startswith('/'):
            lines = self.completion_lines(console.width, 8)
            for line in lines:
                console.print(Text('\n').append(line), end='', crop=False)
            print(f'\x1b[{len(lines)}A', end='')
        elif self.matches:
            for index, (candidate, _, *details) in enumerate(self.matches[max(0, self.index - 7):][:8], max(0, self.index - 7)):
                display = candidate.rstrip()
                if details and len(display) + 1 < width:
                    display += ' ' + details[0][:width - len(display) - 1]
                print(f"\n{'›' if index == self.index else ' '} {display}", end='')
            print(f'\x1b[{min(8, len(self.matches))}A', end='')
        # Cursor position uses printable widths conservatively for common Chinese characters.
        from unicodedata import east_asian_width
        prefix = label + visual.plain[:cursor - start]
        columns = sum(2 if east_asian_width(char) in {'W', 'F'} else 1 for char in prefix)
        print(f'\r\x1b[{columns}C', end='', flush=True)
        self.drawn = True

    def pending_input_lines(self, width, height):
        groups = []
        console = Console(width=width)
        for messages, heading, hint, style in (
                (self.pending_steers, '将在下一次工具调用后发送', ('Esc', '中断并发送补充'), 'dim'),
                (self.queued_messages, '排队中的后续消息', ('Shift+←', '编辑最后一条排队消息'), 'dim italic')):
            if not messages:
                continue
            title = Text('• ', style='dim').append(heading)
            previews = []
            for message in messages:
                wrapped = Text(message.replace('\t', ' '), style=style).wrap(
                    console, max(1, width - 4), overflow='fold')
                previews.append([
                    Text('  ↳ ' if index == 0 else '    ', style='dim').append_text(line)
                    for index, line in enumerate(wrapped[:3])
                ])
                if len(wrapped) > 3:
                    previews[-1][-1] = Text('    …', style=style)
            footer = Text('    ').append(hint[0], style='bold').append(' ' + hint[1], style='dim')
            groups.append((title, previews, footer))
        if height < 1 or not groups:
            return []
        full_height = sum(2 + sum(map(len, previews)) for _, previews, _ in groups)
        if full_height <= height:
            return [line for title, previews, footer in groups for line in
                    (title, *(line for preview in previews for line in preview), footer)]
        lines = []
        for index, (title, previews, _) in enumerate(groups):
            budget = height // len(groups) + (index < height % len(groups))
            if budget < 1:
                continue
            if budget > 1:
                lines.append(title)
                budget -= 1
            if len(previews) > budget:
                if budget > 1:
                    hidden = len(previews) - budget + 1
                    lines.append(Text(f'    … 另有 {hidden} 条', style='dim'))
                    budget -= 1
                else:
                    previews[-1][0].append(f'  +{len(previews) - 1}', style='dim')
            lines.extend(preview[0] for preview in previews[-budget:])
        return lines

    def turn_duration(self, duration):
        console, _, _ = self.transcript_console(self.size().columns)
        caption = f'─ 本轮用时 {duration} '
        console.print(Text(caption + '─' * max(0, min(72, console.width - 1) - cell_len(caption)),
                           style='dim', overflow='ellipsis', no_wrap=True), end='\n\n')

    def render_footer(self, label, size):
        columns, rows = size
        width = columns - 1
        label = set_cell_size(label, min(cell_len(label), width - 4))
        indent_width = cell_len(label)
        available = width - indent_width
        lines = []
        cursor_row, cursor_column = 0, indent_width + 1
        offset = 0
        draft, cursor = self.display_draft()
        for line in draft.plain.replace('\t', ' ').split('\n'):
            for part in chop_cells(line, available) or ['']:
                end = offset + len(part)
                if offset <= cursor <= end:
                    cursor_row = len(lines)
                    cursor_column = indent_width + cell_len(part[:cursor - offset]) + 1
                rendered = draft[offset:end]
                rendered.plain = part
                lines.append(rendered)
                offset = end
            offset += 1  # The underlying draft still contains the explicit newline.
        _, _, (background, _) = self.transcript_console(width)
        metrics = Text(style='chat.metrics')
        status_fields = tuple(filter(None, self.status.split('  ·  ')))

        def status_style(field):
            # Only the primary state gets semantic color. Usage details stay quiet.
            if field.startswith(('失败', '受阻', '已中断', '上下文超限', '输出达上限', '回合达上限')):
                return 'cli.status.failure'
            if field.startswith(('等待', '待确认', '结果待核实')):
                return 'cli.status.waiting'
            if field.startswith(('已完成', '已发送', '就绪')):
                return 'cli.status.success'
            if field.startswith(('工作中', '生成中', '处理中', '恢复中')):
                return 'cli.status.active'
            return 'chat.metrics'

        if self.location:
            status_fields = tuple(field for field in status_fields if not field.startswith(('Token ', '回合 ', '工具 '))
                                  and not re.match(r'字符上下文剩 (?:100|[2-9]\d)%', field))
        for index, field in enumerate(status_fields):
            separator = '  ·  ' if metrics else ''
            if cell_len(separator + field) + metrics.cell_len > width and metrics:
                break
            metrics.append(separator, style='dim').append(
                field, style=status_style(field) if index == 0 else 'dim')
        metrics.truncate(width, overflow='ellipsis')
        if label == '› ' and rows >= 10:
            if self.input_notice or self.matches:
                metrics = Text()
            elif self.command_input and not metrics and not self.activity and self.keymap_offset is None:
                metrics = Text('  ').append('?', style='bold').append(' 查看按键 · Ctrl+V 图片 · Ctrl+Shift+V 文字', style='dim')
        session_rows = bool(self.session_status)
        padded_prompt = label == '› ' and rows >= 10
        padding_rows = 2 if padded_prompt else 0
        activity_rows = bool(self.activity)
        notice_rows = bool(self.input_notice)
        chrome_rows = rows - 2 - session_rows - padding_rows - activity_rows - notice_rows
        # Leave room for input and status while keeping the newest pending messages visible.
        pending = self.pending_input_lines(width, max(0, chrome_rows - 1))
        show_metrics = bool(metrics) and chrome_rows > len(pending)
        spare_rows = rows - show_metrics - session_rows - padding_rows - activity_rows - notice_rows - len(pending) - 1
        input_height = min(len(lines), rows // 2, spare_rows)
        first_line = min(max(0, cursor_row - input_height + 1), len(lines) - input_height)
        footer = self.completion_lines(width, spare_rows - input_height)
        if activity_rows:
            footer.append(Text('• ', style='cli.accent').append(self.activity, style='bold'))
        if self.input_notice:
            footer.append(Text('• ' + self.input_notice, style='cli.error', overflow='ellipsis', no_wrap=True))
        if show_metrics:
            if metrics.plain.startswith(('失败', '受阻', '上下文超限', '输出达上限', '回合达上限')):
                metrics.stylize('cli.error', 0, len(metrics.plain.split('  ·  ', 1)[0]))
            footer.append(metrics)
        footer.extend(pending)
        if self.keymap_offset is not None:
            height = rows - len(footer) - input_height - session_rows - padding_rows - 2
            if height > 0:
                footer.extend(self.keymap_lines(width, height))
        if padded_prompt:
            footer.append(Text(' ', style=background))
        input_offset = len(footer)
        for index, line in enumerate(lines[first_line:first_line + input_height], start=first_line):
            prefix = label if index == 0 else ' ' * indent_width
            prompt = Text(prefix, style=background).append(line)
            if prefix.startswith('›'):
                prompt.stylize('bold', 0, 2)
            if self.command_input and label == '› ' and not draft:
                prompt.append('输入你的问题或任务', style='dim')
            footer.append(prompt)
        if padded_prompt:
            footer.append(Text(' ', style=background))
        if self.session_status:
            margin = '  ' if label == '› ' and width >= 32 else ''
            width -= len(margin)
            caption = self.session_status
            if cell_len(caption) > width and caption.count(' · ') == 2:
                model, directory, title = caption.split(' · ')
                path_title = f'…/{directory.split("/")[-1]} · {title}'
                caption = f'{model} · {path_title}'
                if cell_len(caption) > width:
                    caption = path_title
            status = Text(margin + caption, style='dim')
            if self.command_input and not draft and self.location:
                hint = '← 会话    / 命令    $ 技能' if width >= 56 else '← 会话'
                if self.badge:
                    hint = self.badge + ('    ← 会话' if width >= 56 else '')
                status = navigation.pair(status, Text(hint, style='cli.status.waiting' if '待' in hint else 'dim'), width)
            footer.append(status)
        top = rows - len(footer) + 1
        cursor = top + input_offset + cursor_row - first_line, cursor_column
        self.draw_bottom(size, footer, cursor=cursor)

    def draw_bottom(self, size, lines, *, cursor=None):
        columns, rows = size
        width = max(1, columns - 1)
        console, code, _ = self.transcript_console(width)
        top = rows - len(lines) + 1
        preview = []
        if self.preview and top > 2:
            with console.capture() as capture:
                self.markdown(console, code, self.preview)
            preview = capture.get().rstrip().splitlines()
        tool_lines = list(self.active_tools.values())[:min(3, top - 2)]
        preview_height = top - 2 - len(tool_lines)
        preview = preview[-preview_height:] if preview_height else []
        for name, detail in tool_lines:
            header = self.tool_header(name, '检查中', detail)
            header.truncate(width, overflow='ellipsis')
            with console.capture() as capture:
                console.print(header, end='')
            preview.append(capture.get())
        # Allocate space before drawing, so only empty rows can enter scrollback during redraw.
        # The reply starts at the current transcript cursor and reaches the bottom only when it grows.
        reserve = len(preview) + len(lines)
        footer_rows = []
        for row, line in enumerate(lines, top):
            with console.capture() as capture:
                line.truncate(width, pad=True)
                console.print(line, end='')
            footer_rows.append(f'\x1b[{row};1H\x1b[2K{capture.get()}')
        layout = size, top, tuple(preview), cursor is not None
        if self.footer_frame is not None and self.footer_frame[0] == layout:
            # Keep the existing footer and scrollback in place while editing a draft.
            output = [line for line, old in zip(footer_rows, self.footer_frame[1]) if line != old]
        elif (cursor and self.footer_frame is not None and self.footer_frame[0][3] and self.footer_frame[0][0] == size
              and self.footer_frame[0][1] <= top and self.footer_frame[0][2] == tuple(preview)):
            output = [f'\x1b[{row};1H\x1b[2K' for row in range(self.footer_frame[0][1], top)]
            output.extend(footer_rows)
        else:
            if (cursor and self.footer_frame and self.footer_frame[0][3]
                    and self.footer_frame[0][0] == size and not preview and not self.footer_frame[0][2]):
                # Growing a draft can scroll old input into history. Erase only its previous rows.
                output = [f'\x1b[{row};1H\x1b[2K' for row in range(self.footer_frame[0][1], rows + 1)]
                output.append('\x1b8\r')
            else:
                output = ['\x1b8\r\x1b[J'] if self.footer else []
            output.extend(('\r', '\n' * reserve, f'\x1b[{reserve}A', '\x1b7'))
            output.extend(line + '\n' for line in preview)
            output.extend(footer_rows)
        row, column = cursor or (rows, 1)
        position = f'\x1b[{row};{column}H'
        self.footer_frame = layout, footer_rows
        frame = ''.join(output) + position
        if output and sys.stdout.isatty() and os.environ.get('TERM') != 'dumb':
            frame = '\x1b[?2026h\x1b[?25l' + frame + '\x1b[?25h\x1b[?2026l'
        print(frame, end='', flush=True)
        self.footer = True
        self.drawn = True

    def render_choices(self, size, title, options, selected, *, details=(), hint='↑↓ 选择 · Enter 确认 · Esc 返回',
                       numbered=False):
        width = max(1, size.columns - 1)
        height = max(1, size.lines - 1)
        console, _, (background, _) = self.transcript_console(width)
        visible = min(len(options), 8, max(1, height - 2))
        start = min(max(0, selected - visible + 1), len(options) - visible)
        inset = '    ' if numbered and width >= 40 else '  '
        detail_style = background + Style(dim=True)
        wrapped = [line for detail in details for line in
                   Text(inset + detail, style=detail_style).wrap(console, min(width, 96), overflow='fold')]
        detail_budget = max(0, height - visible - 2)
        # Spend extra rows on spacing only after reserving the options, details and key hints.
        free_rows = max(0, detail_budget - len(wrapped)) if numbered else 0
        section_spacing = free_rows >= 2
        if section_spacing:
            free_rows -= 2 if wrapped else 1
        outer_padding = free_rows >= 2
        if outer_padding:
            free_rows -= 2
        option_spacing = visible > 1 and free_rows >= visible - 1
        if option_spacing:
            free_rows -= visible - 1
        lines = [Text(' ', style=background)] if outer_padding else []
        lines.append(Text(inset + title, style=background + Style(bold=True), overflow='ellipsis'))
        if section_spacing and wrapped:
            lines.append(Text(' ', style=background))
        if len(wrapped) > detail_budget:
            wrapped = [Text(inset + detail, style=detail_style, overflow='ellipsis')
                       for detail in details]
            if len(wrapped) > detail_budget > 1:
                wrapped[detail_budget - 1] = Text('  … 终端高度不足，展开窗口查看完整详情', style=background, overflow='ellipsis')
        lines.extend(wrapped[:detail_budget])
        if section_spacing:
            lines.append(Text(' ', style=background))
        for index in range(start, start + visible):
            focused = index == selected
            if option_spacing and index > start:
                lines.append(Text(' ', style=background))
            prefix = inset[:-2] + ('› ' if focused else '  ')
            if numbered:
                prefix += f'{index + 1}. '
            style = console.get_style('cli.selection') + Style(bold=True) if focused else background
            option = Text(prefix + options[index], style=style, overflow='ellipsis')
            if focused:
                option.stylize('cli.accent', len(inset) - 2, len(inset))
            lines.append(option)
        if height > len(lines):
            if free_rows:
                lines.append(Text(' ', style=background))
            if visible < len(options):
                hint = f'{selected + 1}/{len(options)} · {hint}'
            lines.append(Text(inset + hint, style=detail_style, overflow='ellipsis'))
        if outer_padding:
            lines.append(Text(' ', style=background))
        self.draw_bottom(size, lines[-height:])

    def handle_approval_key(self, key):
        if key in ('paste_start', 'paste_end'):
            self.edit(key)
        if self.pasting:
            return None
        if key in ('up', 'down'):
            self.approval_choice = key == 'up'
        elif key == 'enter':
            return self.approval_choice
        elif self.approval_once and key in (('text', 'o'), ('text', 'O')):
            return 'once'
        elif key in (('text', '1'), ('text', 'y'), ('text', 'Y')):
            return True
        elif key in (('text', '2'), ('text', 'n'), ('text', 'N'), 'escape'):
            return False
        return None

    def handle_keymap(self, key):
        if key is None:
            return False
        if not self.pasting and not self._draft and key == ('text', '?'):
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
                ('Enter', '发送'), ('Ctrl+J', '换行'),
                ('Alt+Enter', '空输入框连接微信 / 换行' if self.wechat_connect_shortcut else '换行'),
                ('Tab', '填入补全'), ('Esc', '关闭补全'), ('Backspace', '向前删除'),
                ('Ctrl+U', '清空草稿'), ('Ctrl+K', '删除后文'),
                ('Delete', '向后删除'), ('Ctrl+V', '粘贴图片'), ('Ctrl+T', '粘贴文字'),
                ('@', '引用文件'), ('$', '选择 Skill'),
                *((('Ctrl+O', '打开主动消息'),) if self.track_focus else ()),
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
        title = Text.assemble(('快捷键', 'bold'), ('  ·  Ctrl+V 粘贴图片  ·  Ctrl+Shift+V 粘贴文字  ·  Esc 关闭', 'dim'))
        if 0 < visible < len(lines):
            title.append('  ·  可滚动', style='dim')
        return [title, *lines[offset:offset + visible]]

    def render_question(self, size, question, options, selected, writing):
        width = max(1, size.columns - 1)
        height = max(1, size.lines - 1)
        console, _, (surface, _) = self.transcript_console(width)
        muted = surface + Style(dim=True)
        selected_style = console.get_style('cli.command.selection')
        inset = '  ' if width >= 20 else ''
        inner = max(1, width - 2 * len(inset))
        lines = []
        if height >= 7:
            lines.append(Text(inset + '问题 1/1（1 个待回答）', style=muted))
        prompt = surface + console.get_style('cli.report.mark')
        freeform = len(options) == 1
        replacement = selected == len(options) - 1
        lines.append(Text(inset + question, style=prompt, overflow='ellipsis'))
        show_notes = writing or bool(self.text)
        spacing = height >= len(options) + 7 + 3 * show_notes
        blank = Text(' ', style=surface)
        if spacing:
            lines = [blank, *lines, blank]
        count = max(1, min(len(options), height - len(lines) - 1 - 2 * spacing - 3 * show_notes))
        first = min(max(0, selected - count + 1), len(options) - count)
        col = min(max(cell_len(name) for name, _ in options) + 7, max(8, inner * 3 // 5))
        for index in range(first, first + (0 if freeform else count)):
            name, detail = options[index]
            focused = index == selected
            style = selected_style if focused else surface
            label = Text(f"{'›' if focused else ' '} {index+1}. {name}", style=style)
            if inner >= 32:
                label.truncate(col-2, overflow='ellipsis')
                label.append(' ' * (col-label.cell_len) + detail, style=style if focused else muted)
            label.truncate(inner, overflow='ellipsis', pad=True)
            lines.append(Text(inset, style=surface).append_text(label))
        cursor = None
        if show_notes:
            # Keep the caret in view, even on narrow terminals with wide characters.
            available = max(1, inner - 3)
            text = self.text.replace('\n', '↵').replace('\t', ' ')
            left = text[:self.cursor]
            visible = chop_cells(left, available)[-1] if left else ''
            line = Text(inset + '› ', style=surface)
            placeholder = '输入新的要求，按 Enter 发送' if replacement else '输入补充要求'
            if freeform:
                placeholder = '输入回答，按 Enter 发送'
            line.append(visible + text[self.cursor:] if text else placeholder, style=surface if text else muted)
            lines.extend([blank, line, blank])
            if writing:
                cursor = (max(1, size.lines - 2 - int(spacing)), min(width, len(inset)+3+cell_len(visible)))
        elif spacing:
            lines.append(blank)
        hint = 'Tab 返回选项 | Enter 提交 | Esc 取消' if writing else '↑↓ 选择 | Tab 补充要求 | Enter 提交 | Esc 取消'
        if freeform:
            hint = 'Enter 发送 | Esc 取消'
        elif replacement and writing:
            hint = 'Enter 发送 | ↑↓ 切换选项 | Esc 取消'
        lines.append(Text(inset + hint, style=muted, overflow='ellipsis'))
        if spacing:
            lines.append(blank)
        self.drawn_size = size
        self.draw_bottom(size, lines[-height:], cursor=cursor)

    def ask_question(self, question, choices, selected=0):
        options = [*choices, ('都不是', '直接输入新的要求')]
        drafts = {}
        writing = selected == len(choices)
        saved, position = self.snapshot(), self.cursor
        self.reset()
        with self.active():
            try:
                while True:
                    if not self.pasting:
                        self.render_question(self.size(), question, options, selected, writing)
                    key = self.key(0.5)
                    if key is None:
                        if self.on_idle and not self.pasting:
                            self.on_idle()
                        continue
                    if self.pasting or key in ('paste_start', 'paste_end', 'paste_text'):
                        writing = True
                        if key == 'paste_text' and not self.pasting:
                            self.paste_clipboard(image=False)
                        else:
                            self.edit(key)
                    elif key in ('escape', 'eof'):
                        return None
                    elif key == 'tab':
                        writing = selected == len(choices) or not writing
                    elif key == 'enter':
                        if selected != len(choices) or self.text.strip():
                            return selected, self.text.strip()
                    elif key in ('up', 'down') or (
                        isinstance(key, tuple) and not writing and key[1] in tuple('123456789')
                        and int(key[1]) <= len(options)
                    ):
                        drafts[selected] = self.snapshot(), self.cursor
                        if isinstance(key, tuple):
                            selected = int(key[1]) - 1
                        else:
                            selected = (selected + (1 if key == 'down' else -1)) % len(options)
                        text, offset = drafts.get(selected, ('', 0))
                        self.reset(text)
                        self.cursor = offset
                        writing = selected == len(choices) or bool(text)
                    elif isinstance(key, tuple) or key in ('left', 'right', 'backspace', 'delete', 'clear', 'clear_tail'):
                        writing = True
                        self.edit(key)
            finally:
                self.clear()
                self.reset(saved)
                self.cursor = position

    def choose(self, label, options, selected, *, details=(), numbered=False, shortcuts=None):
        if not options:
            return None
        title, _, guidance = label.partition('  ↑/↓ ')
        hint = f'↑↓ {guidance}' if guidance else '↑↓ 选择 · Enter 确认 · Esc 返回'
        with self.active():
            try:
                while True:
                    self.clear()
                    self.drawn_size = self.size()
                    self.render_choices(self.drawn_size, title, options, selected, details=details,
                                        hint=hint, numbered=numbered)
                    while (key := self.key(1)) is None and self.drawn_size == self.size():
                        if self.on_idle is not None:
                            self.on_idle()
                        if not self.drawn:
                            break
                    if key in ('paste_start', 'paste_end'):
                        self.edit(key)
                        continue
                    if self.pasting:
                        continue
                    if key == 'enter':
                        return selected
                    if key in ('escape', 'eof'):
                        return None
                    if key in ('up', 'down'):
                        selected = (selected + (-1 if key == 'up' else 1)) % len(options)
                    if isinstance(key, tuple) and key[0] == 'text':
                        value = key[1].lower()
                        if shortcuts and value in shortcuts:
                            return shortcuts[value]
                        if numbered and value in '123456789' and len(value) == 1 and int(value) <= len(options):
                            return int(value) - 1
            finally:
                self.clear()

    def _close_navigation_overlay(self):
        """Remove the navigation rail before returning control to the chat view."""
        # The rail is painted directly at the top-left and therefore is not tracked
        # by ``drawn``. Clear it explicitly so Enter/Esc never leaves a stale rail
        # over the restored conversation. The next render repaints the chat/input.
        print('\x1b[2J\x1b[H', end='', flush=True)
        self.header_key = None
        self.header_rows = 0
        self.footer = False
        self.drawn = False

    def navigate_spaces(self, sessions, refresh, current, work):
        summary = refresh() or {}
        rows, split, index = navigation.destinations(sessions, summary, current, work)
        with self.active():
            previous = None
            while True:
                size = self.size()
                summary = refresh() or {}
                if previous != (size, index, summary):
                    console, _, _ = self.transcript_console(size.columns)
                    lines = navigation.sidebar(size, rows, split, index, summary, self.location, self.recent)
                    print('\x1b[H', end='')
                    console.print(*lines, sep='\n', end='', no_wrap=True)
                    sys.stdout.flush()
                    previous = (size, index, summary)
                key = self.key(.25)
                if key in ('escape', 'left', 'eof'):
                    self._close_navigation_overlay()
                    return None
                if key in ('enter', 'right'):
                    selected = rows[index][0]
                    self._close_navigation_overlay()
                    return selected
                if key in ('up', 'down'):
                    index = (index + (1 if key == 'down' else -1)) % len(rows)
                if key in ('page_up', 'page_down'):
                    step = max(1, size.lines - 9)
                    index = max(0, min(len(rows) - 1, index + (step if key == 'page_down' else -step)))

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
                    if self.on_idle is not None and not self.pasting:
                        self.on_idle()
                    if not self.pasting and self.text != self.dismissed:
                        matches = list(candidates(self.text))
                        if matches != self.matches:
                            self.draft_dirty = True
                            self.matches, self.index = matches, 0
                    # Drain buffered paste bytes before redrawing the draft.
                    needs_redraw = self.draft_dirty or not self.drawn or (self.status is not None and self.drawn_size != self.size())
                    if needs_redraw and not self.pasting:
                        self.render(label)
                    key = self.key(1 if self.on_idle is not None or self.status is not None else None)
                    if key is None:
                        continue
                    if key not in {'paste_image', 'paste_text'} and self.input_notice:
                        self.draft_dirty = True
                        self.input_notice = ''
                    if self.command_input and self.status is not None and self.handle_keymap(key):
                        continue
                    if (key == 'left' and self.command_input and self.track_focus and not self._draft
                            and not self.matches and not self.pasting and self.keymap_offset is None):
                        self.quick_navigation = True
                        return '/resume'
                    if key == 'open_proactive' and self.command_input and self.track_focus:
                        self.open_proactive_draft = self.snapshot()
                        return '/proactive'
                    if (key == 'alt_enter' and self.command_input and self.wechat_connect_shortcut
                            and not self._draft and not self.pasting):
                        return '/wechat bind'
                    if key == 'paste_image' and self.command_input and not self.pasting:
                        self.paste_clipboard(image=True)
                        continue
                    if key == 'paste_text' and self.command_input and not self.pasting:
                        self.paste_clipboard(image=False)
                        continue
                    if key == 'escape' and cancel_on_escape and not self.pasting:
                        return None
                    if self.skill_picker and key in ('enter', 'tab') and not self.pasting:
                        if self.matches:
                            return self.matches[self.index][0]
                        continue
                    if key == 'enter':
                        text = self.text
                        if self.command_input and text.startswith('/') and self.matches and not self.pasted_images:
                            choice = self.matches[self.index][0].rstrip()
                            if text.startswith('/wechat ') and text != choice:
                                # A partial command must never grant access or disconnect an account.
                                self.edit('tab')
                                continue
                            if choice.startswith('/') and (choice.startswith(text) or not text.isascii()) and not any(c.isspace() for c in text):
                                text = choice
                        token = text.lstrip().split(maxsplit=1)[0] if text.strip() else ''
                        if (self.command_input and self.pasted_images and token.startswith('/')
                                and '/' not in token[1:] and token != '/work'):
                            self.input_notice = '此命令不能带图片。请删除图片或改为普通消息。'
                            self.draft_dirty = True
                            continue
                        self.clear()
                        if self.command_input:
                            if token.startswith('$') or (
                                token.startswith('/') and ('/' not in token[1:] or ':' in token)
                            ):
                                return text
                            image_count = len(self.pasted_images)
                            if image_count:
                                self.message(label.rstrip(), text, image_count=image_count)
                                return text
                            if not token:
                                return text
                        if self.status is not None and text.strip():
                            self.message(label.rstrip(), text)
                        else:
                            print(label + text)
                        return text
                    self.edit(key)
            finally:
                self.clear()
