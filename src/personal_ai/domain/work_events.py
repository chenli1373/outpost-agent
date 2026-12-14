"""从用户原话即时回查工作事件，不把助手建议或计划当成用户决定。"""
from datetime import datetime, timedelta
import re

_QUERY = re.compile(r'(?:请你?|麻烦你?)?(?:帮我)?(?:看看|查看|回顾一下|回顾|列出|列一下|说说)?'
                    r'(?:这项工作|这个任务|我们|我)?(?:之前|当时|以前|最近|过去)?(?:我们|我)?'
                    r'(?:做过哪些决定|做了哪些决定|有哪些决定|是怎么决定的|怎么决定的|为什么这么选|为什么这么决定|'
                    r'为什么选这个|为什么这样选|为什么这么定|定了什么|的决定记录|工作事件|工作时间线|工作大事记|工作决定)')
_STATEMENT = re.compile(r'^(?:(今天|昨天|前天)[，, ]*)?(?:我(?:们)?(?:当时)?|当时)?(?:最终|最后|已经|已)?'
                        r'(决定(?:了)?|确定采用|选定了?|选择了|就用|就按|改用|改为|取消了|撤销了|完成了|解决了|确认通过|反馈[：:])(.+)$')
_UNCERTAIN = re.compile(r'如果|假设|要是|比如|例如|可能|也许|打算|建议|准备|还没|尚未|要不要|是否|能否|怎么|哪些|什么|[?？]|[吗呢吧]$')


def event_request(text):
    text = text.strip().rstrip('。？?!！')
    if _QUERY.fullmatch(text):
        return 'timeline' if re.search('时间线|大事记|工作事件', text) else 'decisions'


def events_from_statement(content, created_at):
    recorded = datetime.fromisoformat(created_at) if created_at else None
    for sentence in re.findall(r'[^。！？!?；;\n]+[？?]?', content):
        sentence = sentence.strip()
        if not sentence or len(sentence) > 400 or _UNCERTAIN.search(sentence):
            continue
        prefix = re.fullmatch(r'因为(.+?)[，,](?:所以)?(.+)', sentence)
        statement = prefix[2] if prefix else sentence
        match = _STATEMENT.fullmatch(statement)
        if not match or re.search(r'完成了?后|解决了?后|完成了?再|决定权|决定因素|决定性|还要|将会', statement):
            continue
        relative, verb, detail = match.groups()
        reason = prefix[1] if prefix else None
        if suffix := re.fullmatch(r'(.+?)[，,](?:因为|原因是|理由是)(.+)', detail):
            detail, reason = suffix.groups()
        if verb.startswith(('完成', '解决', '确认通过')):
            kind = '用户报告的结果'
        elif verb.startswith('反馈'):
            kind = '用户反馈'
        elif verb.startswith(('改', '取消', '撤销')):
            kind = '用户变更'
        else:
            kind = '用户决定'
        day = None
        if relative and recorded and recorded.tzinfo is not None:
            day = (recorded.date() - timedelta(days={'今天': 0, '昨天': 1, '前天': 2}[relative])).isoformat()
        yield {'kind': kind, 'statement': verb + detail, 'reason': reason, 'day': day, 'evidence': sentence}
