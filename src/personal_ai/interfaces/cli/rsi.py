"""本机自我优化查询。只响应完整的查询句，不消费任务内容。"""
import re

from ...rsi.queries import progress_query as progress_query
from ...rsi.versions import version_notice


def progress_text(data, pending):
    if not data['total']:
        return '目前没有等你确认的改进。' if pending else '这台设备上还没有自我优化记录。'
    heading = '等你确认的改进' if pending else '自我优化 · 按类别查看最近记录'
    lines = [heading]
    for item in data['items']:
        number = item['id'].split(':')[-1]
        lines.append(f"  {item['label']} #{number}  {item['message']}")
    if data['total'] > len(data['items']):
        lines.append(f"共 {data['total']} 条，已显示 {len(data['items'])} 条。")
    packages = [item['id'].split(':')[1] for item in data['items'] if item['id'].startswith('package:')]
    if packages:
        lines.append(f'想了解原因，可以说“查看技能修订{packages[0]}”。')
    if not pending:
        lines.append('只看需要你处理的事项，可以问“哪些改进还在等我确认？”')
    return '\n'.join(lines)


def quality_text(data):
    scope = '近七天生成的成果' if data.get('recent') else '本机全部成果'
    lines = [f'自我优化 · {scope}的审核记录']
    for key, label in [('reply', '回复'), ('file', '文件')]:
        group = data.get(key)
        if not group or not group['total']:
            continue
        line = (f"{label}首审 {group['total']} 份 · 直接通过 {group['passed']} · 通过并附建议 {group['advice']}"
                f" · 要求修改 {group['revise']} · 缺少依据 {group['missing']}")
        if group['unknown']:
            line += f" · 结论未知 {group['unknown']}"
        lines.append(line)
    if len(lines) == 1:
        return f'{scope}中还没有保存的回复或文件审核记录。'
    pairs = data.get('comparison')
    if pairs and pairs['total']:
        lines.append(f"同稿复核 {pairs['total']} 份 · 结论不同 {pairs['disagreements']} · 无法比较 {pairs['unknown']}")
    lines.append('可选建议无需返工。仅凭审核记录还无法判断误判率。')
    return '\n'.join(lines)


def explanation_query(text, previous):
    text = re.sub(r'[\s，,]', '', text).rstrip('？?。！!')
    if match := re.fullmatch(r'(?:/rsi(?:技能)?|(?:看看|解释一下|查看)?(?:整套)?技能(?:修订|改进|优化))#?([1-9][0-9]{0,17})(?:的)?(?:原因|详情|为什么要改)?', text):
        return [match[1]]
    if previous and re.fullmatch(r'(?:这次|刚才|这个)?(?:为什么要改|为什么改|改了什么|为啥要改|有什么风险|怎么验证)(?:呢|的)?', text):
        return previous
    return []


def explanation_text(detail):
    verdict = (detail.get('review') or {}).get('verdict')
    status = {'pass': '独立审查通过', 'revise': '审查要求修改', 'clarify': '需要补充说明'}.get(verdict, '尚无独立审查结论')
    if detail.get('version_state') and detail['status'] != 'superseded':
        status += ' · ' + version_notice(detail['version_state'])
    elif detail.get('published'):
        status += ' · 曾发布，当前版本以项目设置为准'
    elif detail.get('status') == 'superseded':
        status += ' · 已有更新的要求'
    else:
        status += ' · 尚未发布'
    lines = [f"技能修订 #{detail['id']} · {status}"]
    note = detail.get('reflection')
    if not note:
        return lines[0] + '\n这次没有保存修改说明，无法从记录确认修改原因。'
    for key, label in [('problem', '发现的问题'), ('change', '计划怎么改'), ('scope', '适用范围'),
                       ('evidence', '依据'), ('hypothesis', '推测原因'), ('benefit', '预期效果'),
                       ('risk', '可能影响'), ('check', '验证方法')]:
        lines.append(f'  {label}  {note[key]}')
    if not detail.get('comparisons'):
        lines.append('还没有实际任务的对照记录。')
    else:
        lines.append(f"已有 {len(detail['comparisons'])} 次对照记录，具体效果需核对对照结果。")
    return '\n'.join(lines)


def experience_text(entries):
    if not entries:
        return '这个项目还没有可查看的技能修订经验。'
    lines = ['本项目最近的技能修订经验']
    for entry in entries:
        status = '已有更新的要求' if entry['superseded'] else version_notice(entry['version'])
        lines.append(f"技能修订 #{entry['revision']} · {status}")
        note = entry.get('reflection')
        if note:
            lines.extend([f"  做法  {note['change']}", f"  适用范围  {note['scope']}", f"  留意  {note['risk']}"])
        for old in entry['previous']:
            reason = '独审退回' if old['verdict'] == 'revise' else '试验后退回'
            lines.append(f"  第 {old['attempt']} 轮{reason}  " + old.get('reflection', {}).get('change', '未记录改法'))
        if entry['evaluation']:
            result = '已完成' if entry['evaluation_status'] == 'succeeded' else '未完成'
            lines.append(f"  对照 #{entry['evaluation']} {result}，效果请查看评测记录。")
        elif not entry['published_at']:
            lines.append('  尚无对照结果。')
    lines.append(f"想看具体依据，可以说“查看技能修订{entries[0]['revision']}”。")
    return '\n'.join(lines)


def show_rsi_panel(composer, call_api):
    from .status_panel import show_status_panel

    recent = call_api('/rsi')
    pending = call_api('/rsi?pending=true')
    records = {item['id']: item for item in recent['items'] + pending['items']}
    viewed = []

    def page(tab):
        if tab == 0:
            return [(None, '本机记录', f"{recent['total']} 条"),
                    (None, '等你确认', f"{pending['total']} 条"),
                    (None, '查看方法', '左右切页，选中一项按回车查看原因和进度。'),
                    (None, '统计范围', '各类记录分别按新到旧排列。审查通过后仍需核对是否已启用。')]
        if tab == 3:
            return [(None, line, None) for line in quality_text(call_api('/rsi/quality')).splitlines()]
        data = pending if tab == 2 else recent
        if not data['total']:
            return [(None, progress_text(data, tab == 2), None)]
        rows = [(item['id'], f"{item['label']} #{item['id'].split(':')[1]}", item['message']) for item in data['items']]
        if len(rows) < data['total']:
            rows.append((None, f"显示各类最近记录，共展示 {len(rows)} / {data['total']} 条。", None))
        return rows

    def detail(key):
        item = records[key]
        kind, number = key.split(':')
        if kind == 'package':
            lines = explanation_text(call_api('/skill-library/revisions/' + number)).splitlines()
            viewed[:] = [number]
            return [(None, '进度', item['message'])] + [(None, line, None) for line in lines]
        return [(None, item['label'], '#' + number), (None, '进度', item['message'])]

    show_status_panel(composer, page, tabs=('概览', '近期改进', '待确认', '审核历史'), heading='自我优化', detail=detail)
    return viewed
