"""Inline, keyboard-driven status panel. Keep terminal scrollback and selection native."""

from concurrent.futures import Future
from threading import Thread

from rich.cells import cell_len
from rich.text import Text

from .terminal import TERMINAL_CONTROLS, outpost_version


STATUS_TABS = ('Overview', 'Configuration', 'Session', 'Tasks', 'Permissions', 'Storage')
STORAGE_TAB = STATUS_TABS.index('Storage')
TASKS_TAB = STATUS_TABS.index('Tasks')
PERMISSIONS_TAB = STATUS_TABS.index('Permissions')
# The same column is used on every page, even when the pages are loaded lazily.
_LABEL_WIDTH = cell_len('已记住的只读范围')


class BalanceRefresh:
    """Keep one connection's last result. Workers never write to the terminal or shared cache."""
    def __init__(self):
        self.identity = self.request = self.cached = None

    def start(self, identity, fetch):
        if identity != self.identity:
            self.identity, self.cached = identity, None
        elif self.request is not None:
            if not self.request.done():
                return self.request
            self.read(self.request)
        request = self.request = Future()

        def run():
            try:
                request.set_result(fetch())
            except Exception as error:
                request.set_exception(error)

        Thread(target=run, daemon=True, name='balance-refresh').start()
        return request

    def read(self, request):
        if request is not self.request:
            return None, ValueError('连接已改变'), False
        if not request.done():
            return self.cached, None, True
        error = request.exception()
        if error is None:
            self.cached = request.result()
        return self.cached, error, False


def _clean(value):
    return ' '.join(str(value).translate(TERMINAL_CONTROLS).split())


def _tab_bar(width, active, tabs=STATUS_TABS):
    first, last = active, active + 1

    def occupied(start, stop):
        return (sum(cell_len(name) + 2 for name in tabs[start:stop]) + stop - start - 1
                + (2 if start > 0 else 0) + (2 if stop < len(tabs) else 0))

    while first and occupied(first - 1, last) <= width:
        first -= 1
    while last < len(tabs) and occupied(first, last + 1) <= width:
        last += 1
    line = Text()
    if first and occupied(first, last) <= width:
        line.append('‹ ', 'dim')
    for index in range(first, last):
        if index > first:
            line.append(' ')
        line.append(f' {tabs[index]} ', 'cli.report.tab' if index == active else 'dim')
    if last < len(tabs) and occupied(first, last) <= width:
        line.append(' ›', 'dim')
    return line


def _report_lines(console, width, rows, *, tasks=False):
    label_width = min(_LABEL_WIDTH, width // 3)
    value_column = label_width + 3
    lines = []
    for task_id, label, value in rows:
        label = _clean(label)
        if task_id is not None:
            line = Text(label)
            if value:
                line.append(f'  ·  {_clean(value)}', 'dim')
            line.truncate(width, overflow='ellipsis')
            lines.append(line)
        elif value is None and tasks:
            lines.append(Text(label, 'dim', overflow='ellipsis'))
        elif value is None:
            lines.extend(Text(label, 'dim').wrap(console, width, overflow='fold'))
        elif width - value_column < 2:
            lines.extend(Text(f'{label}: {_clean(value)}').wrap(console, width, overflow='fold'))
        else:
            name = Text(label, 'dim')
            name.truncate(label_width, overflow='ellipsis')
            # Print the colon alongside the label and leave two cells before the value.
            name.append(':' + ' ' * (value_column - name.cell_len - 1), 'dim')
            value_style = 'dim' if value == '未知' else ''
            wrapped = Text(_clean(value), value_style).wrap(console, width - value_column, overflow='fold')
            lines.append(name.append(wrapped[0]) if wrapped else name)
            lines.extend(Text(' ' * value_column).append(line) for line in wrapped[1:])
    return lines


def _footer(width, has_selection, scrollable, *, detail=False):
    hints = [] if detail else [('←/→', '切页')]
    if has_selection:
        hints.extend([('↑/↓', '选择'), ('Enter', '打开')])
    elif scrollable:
        hints.append(('↑/↓', '滚动'))
    hints.append(('Esc', '返回' if detail else '关闭'))
    for compact in (False, True):
        line = Text()
        for key, label in hints:
            if line:
                line.append('  ' if compact else ' · ', 'dim')
            line.append(key, 'cli.report.key')
            if not compact:
                line.append(' ' + label, 'dim')
        if line.cell_len <= width:
            break
    return line


def _draw(composer, size, tab, pages, offset, selected, version, *, tabs=STATUS_TABS, heading='Session status'):
    width = max(1, size.columns - 1)
    gutter = 2 if width >= 12 else 0
    content_width = width - 2 * gutter
    console, _, (surface, _) = composer.transcript_console(width)
    report = _report_lines(console, content_width, pages[tab], tasks=tabs == STATUS_TABS and tab == TASKS_TAB)
    # Hold the footer in place across the loaded reports, constrained by the terminal viewport.
    available = max(0, size.lines - 2)
    spacious = available >= 10
    header_rows = 4 if spacious else min(2, max(0, available - 2))
    max_body = max(0, available - header_rows - (4 if spacious else 1))
    desired = max(len(report), *(len(rows) for rows in pages.values()))
    height = min(max_body, max(1, desired))
    if selected is not None and height:
        offset = max(min(offset, selected), selected - height + 1)
    offset = min(offset, max(0, len(report) - height))

    def surface_line(content=None, *, marker=' ', trailing=' ', focused=False):
        line = Text(style=surface)
        if gutter:
            line.append(marker + ' ')
        if content is not None:
            content.truncate(content_width, overflow='ellipsis', pad=True)
            if focused:
                content.stylize('cli.command.selection')
                if gutter:
                    line.stylize('cli.command.selection', 0, 1)
            line.append(content)
        elif gutter:
            line.append(' ' * content_width)
        if gutter:
            line.append(trailing + ' ', 'cli.report.mark')
        line.truncate(width, pad=True)
        return line

    title = Text.assemble(('>_ ', 'cli.report.mark'), (heading, 'bold'))
    if version and title.cell_len + len(version) + 3 <= content_width:
        title.append(' ' * (content_width - title.cell_len - len(version) - 1))
        title.append(f'v{version}', 'dim')
    tab_bar = _tab_bar(content_width, tab, tabs)
    frame = [surface_line()] if spacious else []
    if header_rows > 1:
        frame.append(surface_line(title))
    if spacious:
        frame.append(surface_line())
    frame.append(surface_line(tab_bar))
    if spacious:
        frame.append(surface_line())
    for row in range(height):
        index = offset + row
        focused = index == selected
        trailing = ' '
        if row == 0 and offset:
            trailing = '↑'
        if row == height - 1 and offset + height < len(report):
            trailing = '↓'
        frame.append(surface_line(report[index] if index < len(report) else None,
                                  marker='›' if focused else ' ', trailing=trailing, focused=focused))
    if spacious:
        frame.append(surface_line())
    if available >= 2:
        frame.append(surface_line(_footer(content_width, selected is not None, height < len(report), detail=len(tabs) == 1)))
    if spacious:
        frame.append(surface_line())
    composer.draw_bottom(size, frame)
    return offset, height, len(report)


def show_status_panel(composer, load_page, *, start=0, tabs=STATUS_TABS, heading='Session status', detail=None):
    """Return a selected task ID, or None when the panel is dismissed."""
    pages, choices, positions, offsets = {}, {}, {}, {}
    tab = start
    opened = None
    version = outpost_version()
    with composer.active():
        try:
            while True:
                if tab not in pages:
                    pages[tab] = load_page(tab)
                    choices[tab] = [index for index, row in enumerate(pages[tab]) if row[0] is not None]
                    positions[tab] = offsets[tab] = 0
                rows, selectable = pages[tab], choices[tab]
                selected = selectable[positions[tab]] if selectable else None
                size = composer.size()
                if opened is None:
                    offset, height, report_height = _draw(composer, size, tab, pages, offsets[tab], selected,
                                                          version, tabs=tabs, heading=heading)
                    offsets[tab] = offset
                else:
                    offset, height, report_height = _draw(composer, size, 0, {0: opened}, detail_offset, None,
                                                          version, tabs=('详情',), heading=heading)
                    detail_offset = offset
                while True:
                    refreshing = tab == 0 and getattr(load_page, 'waiting', False)
                    key = composer.key(0.05 if refreshing else 0.25)
                    if key is None and refreshing:
                        updated = load_page(tab)
                        if updated != pages[tab]:
                            pages[tab] = updated
                            break
                    if key == 'paste_start':
                        # Drain bracketed paste without applying it to the hidden composer draft.
                        composer.pasting = True
                    elif key == 'paste_end':
                        composer.pasting = False
                    elif not composer.pasting and (key in ('left', 'right', 'up', 'down', 'escape', 'eof')
                                                    or (key == 'enter' and selected is not None)):
                        break
                    if size != composer.size():
                        key = None
                        break
                if opened is not None and key != 'eof':
                    if key == 'escape':
                        opened = None
                    elif key in ('up', 'down'):
                        detail_offset = min(max(0, offset + (1 if key == 'down' else -1)), max(0, report_height - height))
                    continue
                if key in ('escape', 'eof'):
                    return None
                if key == 'enter':
                    if detail is None:
                        return rows[selected][0]
                    opened = detail(rows[selected][0])
                    detail_offset = 0
                    continue
                if key in ('left', 'right'):
                    tab = (tab + (-1 if key == 'left' else 1)) % len(tabs)
                elif key in ('up', 'down'):
                    direction = -1 if key == 'up' else 1
                    if selectable:
                        position = positions[tab] + direction
                        positions[tab] = min(max(0, position), len(selectable) - 1)
                    else:
                        offsets[tab] = min(max(0, offset + direction), max(0, report_height - height))
        except EOFError:
            return None
        finally:
            composer.pasting = False
            composer.clear()
