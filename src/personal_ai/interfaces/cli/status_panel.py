"""Inline, keyboard-driven status panel. Keep terminal scrollback and selection native."""

from rich.cells import cell_len
from rich.text import Text

from .terminal import TERMINAL_CONTROLS


STATUS_TABS = ('概览', '配置', '会话', '任务')
TASKS_TAB = len(STATUS_TABS) - 1


def _clean(value):
    return ' '.join(str(value).translate(TERMINAL_CONTROLS).split())


def _draw(composer, size, tab, rows, offset, selected):
    width = max(1, min(84, size.columns - 1))
    # Leave one terminal row for the cursor after the last printed line.
    boxed = width >= 24 and size.lines >= 8
    inner = width - 4 if boxed else width
    height = max(0, min(14, size.lines - (7 if boxed else 3)))
    tabs = Text()
    if inner >= 28:
        for index, name in enumerate(STATUS_TABS):
            if index:
                tabs.append('  ')
            style = 'cli.command.selection' if index == tab else 'cli.status.secondary'
            tabs.append(f' {name} ', style)
    else:
        tabs.append(f' {STATUS_TABS[tab]} ', 'cli.command.selection')
    if selected is not None:
        offset = min(offset, selected)
        offset = max(offset, selected - height + 1)
    offset = min(offset, max(0, len(rows) - height))
    lines = [tabs]
    if boxed:
        lines.append(Text())
    for index, (task_id, label, value) in enumerate(rows[offset:offset + height], offset):
        if task_id is not None:
            active = selected == index
            row = Text(f'{"›" if active else " "} {_clean(label)}', 'cli.accent' if active else '')
            if value:
                row.append(f'  ·  {_clean(value)}', 'cli.status.secondary')
        elif value is None:
            row = Text(_clean(label), 'bold' if tab == TASKS_TAB else 'cli.status.secondary')
        else:
            row = Text(f'{_clean(label)}  ', 'cli.status.secondary')
            row.append(_clean(value))
        lines.append(row)
    if boxed:
        # Keep the edges in place when switching between pages of different lengths.
        lines.extend(Text() for _ in range(height - min(height, len(rows)) + 1))
    hint = '←/→ 切页'
    if selected is not None:
        hint += ' · ↑/↓ 选任务 · Enter 打开' if inner >= 50 else ' ↑/↓ Enter'
    elif len(rows) > height:
        hint += ' · ↑/↓ 滚动'
    hint += ' · Esc 返回' if inner >= 34 else ' Esc'
    lines.append(Text(hint, 'cli.status.secondary'))
    frame = Text()
    border = 'cli.status.secondary'
    if boxed:
        frame.append('╭─ ', border)
        title = 'Outpost 状态'
        frame.append(title, 'bold')
        frame.append(' ' + '─' * (width - cell_len(title) - 5) + '╮\n', border)
    for line in lines:
        line.truncate(inner, overflow='ellipsis')
        if boxed:
            frame.append('│ ', border)
        frame.append(line)
        if boxed:
            frame.append(' ' * (inner - line.cell_len))
            frame.append(' │', border)
        frame.append('\n')
    if boxed:
        frame.append('╰' + '─' * (width - 2) + '╯\n', border)
    composer.draw_bottom(size, list(frame.split())[:max(1, size.lines)])
    return offset, height


def show_status_panel(composer, load_page, *, start=0):
    """Return a selected task ID, or None when the panel is dismissed."""
    pages, choices, positions, offsets = {}, {}, {}, {}
    tab = start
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
                offset, height = _draw(composer, size, tab, rows, offsets[tab], selected)
                offsets[tab] = offset
                while True:
                    key = composer.key(0.25)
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
                if key in ('escape', 'eof'):
                    return None
                if key == 'enter':
                    return rows[selected][0]
                if key in ('left', 'right'):
                    tab = (tab + (-1 if key == 'left' else 1)) % len(STATUS_TABS)
                elif key in ('up', 'down'):
                    direction = -1 if key == 'up' else 1
                    if selectable:
                        position = positions[tab] + direction
                        positions[tab] = min(max(0, position), len(selectable) - 1)
                    else:
                        offsets[tab] = min(max(0, offset + direction), max(0, len(rows) - height))
        except EOFError:
            return None
        finally:
            composer.pasting = False
            composer.clear()
