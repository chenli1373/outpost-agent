"""本机自我优化查询。只响应完整的查询句，不消费任务内容。"""
import re

from ...rsi.versions import version_notice


def progress_query(text):
    text = re.sub(r'[\s，,]', '', text).rstrip('？?。！!')
    if text in ('/rsi', '/rsi待确认'):
        return 'pending' if text.endswith('待确认') else 'all'
    text = re.sub(r'^(?:请问|请|麻烦你)?(?:帮我)?(?:看看|查一下|看一下|查看|查询|说说)?', '', text)
    if text == '/rsi经验' or re.fullmatch(
            r'(?:你|你在)?(?:这个项目|本项目|当前项目|这里)(?:里|中)?(?:最近)?(?:学到了?什么|积累了什么经验|有哪些经验|的优化经验)', text):
        return 'experience'
    if text == '/rsi审核' or re.fullmatch(
            r'(?:你的|你|最近|近七天|近7天|这几天|目前|本机)?(?:自我优化的?)?(?:审核|审查)(?:结果统计|统计|质量|情况|通过了多少|有多少分歧)(?:怎么样|如何|呢)?', text):
        return 'recent_quality' if text.startswith(('最近', '近七天', '近7天', '这几天')) else 'quality'
    if re.fullmatch(r'(?:最近)?(?:哪些|有没有|有什么)(?:自我)?(?:改进|优化)(?:还)?(?:在等我|需要我|等我|待)(?:确认|处理|决定)(?:的|吗|呢)?', text):
        return 'pending'
    if re.fullmatch(r'(?:你|你自己|系统)?(?:最近|这几天|现在|目前)?(?:自我优化|自我改进|自动优化)(?:的)?(?:进度|记录|状态|怎么样了?|进行到哪(?:了|一步了?|里了?)|到哪了)?(?:呢|呀|啊)?', text) or re.fullmatch(
            r'你(?:最近|这几天)(?:自己)?(?:学到了?|优化了|改进了)(?:什么|啥|哪些地方)', text):
        return 'all'
    return None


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
