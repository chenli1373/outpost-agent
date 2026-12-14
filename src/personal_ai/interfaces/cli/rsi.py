"""本机自我优化查询。只响应完整的查询句，不消费任务内容。"""
import re


def progress_query(text):
    text = re.sub(r'[\s，,]', '', text).rstrip('？?。！!')
    if text in ('/rsi', '/rsi待确认'):
        return 'pending' if text.endswith('待确认') else 'all'
    text = re.sub(r'^(?:请问|请|麻烦你)?(?:帮我)?(?:看看|查一下|看一下|查看|查询|说说)?', '', text)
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
    if not pending:
        lines.append('只看需要你处理的事项，可以问“哪些改进还在等我确认？”')
    return '\n'.join(lines)
