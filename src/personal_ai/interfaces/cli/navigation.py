"""Shared terminal presentation for the two conversation spaces."""
from rich.text import Text
from rich.cells import chop_cells


def clean(value):
    return ' '.join(''.join(c for c in str(value) if c.isprintable() or c.isspace()).split())


def counts(summary):
    proactive = summary.get('proactive_messages', summary.get('main_conversation', {}))
    work = summary.get('work_tasks', {})
    return tuple(f'{n} {label}' if n else '' for n, label in (
        (proactive.get('unread_count'), '未读'), (work.get('pending_approval'), '待审批'),
        (work.get('needs_attention'), '待处理'), (work.get('running'), '运行中')))


def pair(left, right, width):
    right.truncate(width, overflow='ellipsis')
    left.truncate(max(0, width - right.cell_len - 2), overflow='ellipsis')
    return left.append(' ' * max(0, width - left.cell_len - right.cell_len), style='none').append(right)


def heading(width, height, version, session, model, directory, badge):
    title = Text('Outpost', style='bold')
    if version:
        title.append('  v' + version, style='dim not bold')
    location = Text(session, style='bold')
    state = Text(badge, style='cli.status.waiting' if '待' in badge else 'cli.status.active')
    if height < 12:
        state.truncate(width // 2, overflow='ellipsis')
        return [pair(location, state, width)]
    # Model identity belongs to the input footer. Keep the top shell focused
    # on where the user is and what the workspace is doing.
    lines = [pair(title, location, width)]
    if directory:
        lines.append(pair(Text(directory, style='dim'), state, width))
    else:
        lines.append(state)
    return lines


def space_sessions(sessions):
    """Return the main conversation and proactive messages as separate groups.

    Work remains a view/object under the main conversation; the terminal only
    exposes two conversation types and keeps the legacy session IDs intact.
    """
    main, proactive, projects = [], [], {}
    for item in sessions:
        identifier = str(item['session_id'])
        if identifier.startswith('proactive-chat:'):
            proactive.append(item)
        elif identifier.startswith('main-conversation:'):
            main.append(item)
        else:
            projects.setdefault(item.get('directory'), []).append(item)
    if not main:
        main.insert(0, dict(session_id='main', title='当前主会话', status='', directory='主会话'))
    hub = dict(session_id='hub', title='工作总览', status='', directory='工作进展')
    return main + proactive + [hub] + [item for group in projects.values() for item in group], len(main) + len(proactive)


def destinations(sessions, summary, current, work):
    items, split = space_sessions(sessions)
    rows = [(str(item['session_id']), clean(item['title']), item.get('status') == '未读') for item in items]
    if not current:
        owner = summary.get('main_conversation', summary.get('main_conversation', {})).get('active_session_id')
        current = 'hub' if work else f'main-conversation:{owner}'
    index = next((i for i, row in enumerate(rows) if row[0] == current), split if work else 0)
    return rows, split, index


def sidebar(size, rows, split, selected, summary, session, recent):
    width, height = max(1, size.columns - 1), max(1, size.lines - 1)
    left = min(38, max(28, width // 3)) if width >= 68 else width
    unread, approval, attention, running = counts(summary)
    rail = []
    for i, (identifier, title, unread_item) in enumerate(rows):
        proactive_row = identifier.startswith('proactive-chat:')
        if i in (0, split) or proactive_row and (i == 0 or not rows[i - 1][0].startswith('proactive-chat:')):
            if i:
                rail.append(Text())
            if i == split:
                heading_text, info = '工作进展', ' · '.join(filter(None, (approval, attention, running)))
            elif proactive_row:
                heading_text, info = '主动消息', unread
            else:
                heading_text, info = '主会话', ''
            rail.append(Text('  ' + heading_text, style='bold'))
            if info:
                rail.append(Text('  ' + info, style='dim'))
        if i == selected:
            focus = len(rail)
        selected_row = i == selected
        line = Text('› ' if selected_row else '  ')
        line.append(('● ' if unread_item else '') + title)
        line.truncate(left, overflow='ellipsis', pad=selected_row)
        # Keep the highlight confined to the navigation rail. A base style on
        # ``line`` leaks into the conversation body when the row is extended.
        if selected_row:
            line.stylize('cli.command.selection')
        rail.append(line)
    available = max(1, height - 3)
    start = max(0, min(focus - available // 2, len(rail) - available))
    rail = [Text('  会话', style='bold'), Text()] + rail[start:start + available]
    rail.extend(Text() for _ in range(height - len(rail) - 1))
    rail.append(Text('  ↑↓ 选择  ↵ 打开  ← 返回', style='dim'))
    body = [Text(session, style='bold'), Text()]
    if width > left:
        for speaker, message in recent:
            body.append(Text(speaker, style='dim'))
            body.extend(Text(chunk) for chunk in chop_cells(message, width - left - 6)[:5])
            body.append(Text())
    for i, row in enumerate(rail[:height]):
        row.truncate(left, overflow='ellipsis', pad=True)
        if width > left:
            row.append(' │  ', style='dim')
            if i < len(body):
                row.append(body[i])
        row.truncate(width, overflow='ellipsis')
        yield row
