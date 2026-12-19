"""Shared terminal presentation for the two conversation spaces."""
from rich.text import Text
from rich.cells import chop_cells


def clean(value):
    return ' '.join(''.join(c for c in str(value) if c.isprintable() or c.isspace()).split())


def counts(summary):
    daily = summary.get('daily_chat', {})
    work = summary.get('work_tasks', {})
    return tuple(f'{n} {label}' if n else '' for n, label in (
        (daily.get('unread_count'), '未读'), (work.get('pending_approval'), '待审批'),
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
    lines = [pair(title, location, width), pair(Text(model, style='dim'), state, width)]
    if directory:
        lines.append(Text(directory, style='dim', overflow='ellipsis', no_wrap=True))
    return lines


def space_sessions(sessions):
    daily, projects = [], {}
    for item in sessions:
        if str(item['session_id']).startswith(('daily-chat:', 'proactive-chat:')):
            daily.append(item)
        else:
            projects.setdefault(item.get('directory'), []).append(item)
    if not any(str(item['session_id']).startswith('daily-chat:') for item in daily):
        daily.insert(0, dict(session_id='daily', title='当前对话', status='', directory='日常聊天'))
    hub = dict(session_id='hub', title='总会话', status='', directory='工作任务')
    return daily + [hub] + [item for group in projects.values() for item in group], len(daily)


def destinations(sessions, summary, current, work):
    items, split = space_sessions(sessions)
    rows = [(str(item['session_id']), clean(item['title']), item.get('status') == '未读') for item in items]
    if not current:
        owner = summary.get('daily_chat', {}).get('active_session_id')
        current = 'hub' if work else f'daily-chat:{owner}'
    index = next((i for i, row in enumerate(rows) if row[0] == current), split if work else 0)
    return rows, split, index


def sidebar(size, rows, split, selected, summary, session, recent):
    width, height = max(1, size.columns - 1), max(1, size.lines - 1)
    left = min(38, max(28, width // 3)) if width >= 68 else width
    unread, approval, attention, running = counts(summary)
    rail = []
    for i, (_, title, unread_item) in enumerate(rows):
        if i in (0, split):
            if i:
                rail.append(Text())
            rail.append(Text('  ' + ('工作任务' if i else '日常聊天'), style='bold'))
            info = ' · '.join(filter(None, (approval, attention, running))) if i else unread
            if info:
                rail.append(Text('  ' + info, style='dim'))
        if i == selected:
            focus = len(rail)
        line = Text('› ' if i == selected else '  ', style='cli.command.selection' if i == selected else '')
        line.append(('● ' if unread_item else '') + title)
        line.truncate(left, overflow='ellipsis', pad=i == selected)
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
