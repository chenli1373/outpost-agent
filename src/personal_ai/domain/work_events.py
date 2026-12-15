"""从用户原话即时回查工作事件，不把助手建议或计划当成用户决定。"""
from datetime import datetime, timedelta
import re

from .preference import practice_key

_QUERY = re.compile(r'(?:请你?|麻烦你?)?(?:帮我)?(?:看看|查看|回顾一下|回顾|列出|列一下|说说)?'
                    r'(?:这项工作|这个任务|我们|我)?(?:之前|当时|以前|最近|过去)?(?:我们|我)?'
                    r'(?:做过哪些决定|做了哪些决定|有哪些决定|是怎么决定的|怎么决定的|为什么这么选|为什么这么决定|'
                    r'为什么选这个|为什么这样选|为什么这么定|定了什么|的决定记录|工作事件|工作时间线|工作大事记|工作决定)')
_STATEMENT = re.compile(r'^(?:(今天|昨天|前天)[，, ]*)?(?:我(?:们)?(?:当时)?|当时)?(?:最终|最后|已经|已)?'
                        r'(决定(?:了)?|确定采用|选定了?|选择了|就用|就按|改用|改为|取消了|撤销了|完成了|解决了|确认通过|反馈[：:])(.+)$')
_UNCERTAIN = re.compile(r'如果|假设|要是|比如|例如|可能|也许|打算|建议|准备|还没|尚未|要不要|是否|能否|怎么|哪些|什么|[?？]|[吗呢吧]$')


def practice_status_request(text):
    return bool(re.fullmatch(r'(?:请你?|麻烦你?)?(?:帮我|给我)?(?:看看|查看|查一下)?'
                             r'(?:(?:之前|上次|刚才|这次|以前)的做法(?:记住了吗|用上了吗|生效了吗|现在怎么样了)|'
                             r'这些做法后来怎么样了|哪些做法已经记住了)', text.strip().rstrip('。？?!！')))


def event_request(text):
    text = text.strip().rstrip('。？?!！')
    if practice_status_request(text):
        return 'patterns'
    if re.fullmatch(r'(?:请你?|麻烦你?)?(?:帮我|给我)?(?:看看|查看|总结一下|总结)?(?:这些工作有哪些共同点|哪些做法反复有效|之前的做法记住了吗|这些做法后来怎么样了|哪些做法已经记住了|之前的做法用上了吗|以前哪些办法管用|哪些做法可以复用|之前有什么好办法|我常用的做法|有哪些做法值得保留|重复出现的做法|跨工作复盘)', text):
        return 'patterns'
    if re.fullmatch(r'(?:请你?|麻烦你?)?(?:帮我|给我|我们来)?(?:复盘(?:一下|下)?(?:这项工作|这个任务|这件事|这次工作)|(?:看看|查看)?工作复盘|这项工作怎么做成的)', text):
        return 'review'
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


_REVIEW = re.compile(r'^(?:我(?:们)?(?:发现|觉得|认为)?|这次)?(有效的做法[：:]|成功的关键是|最有用的是|最管用的是|最有效的是|最有帮助的是|靠的是|失败的原因是|失败原因[：:]|问题出在|踩的坑是|需要改进的是|下次要注意|不适合的做法是|不适用的是)(.+)$')


def review_observations(content):
    """保留用户自己的归因，不从验收结果反推成功原因。"""
    for sentence in re.split(r'[。；;！!\n]', content):
        sentence = sentence.strip()
        match = _REVIEW.fullmatch(sentence)
        if len(sentence) > 400 or _UNCERTAIN.search(sentence):
            continue
        if match:
            useful = match[1].startswith(('有效', '成功', '最', '靠'))
            method = match[2].strip()
        elif suffix := re.fullmatch(r'(?:我觉得|这次)?(.{3,100}?)(?:这个办法|这个做法|这一点|这招|这一步)?(?:确实|真的)?(很管用|很有效|很有用|很有帮助|不适合|不管用|没用|不太合适)', sentence):
            method = suffix[1].strip(' ，,')
            if re.search(r'不是|不觉得|并不|没有|但是|不过|未必|不一定|别人说|听说', method):
                continue
            useful = suffix[2].startswith('很')
        else:
            continue
        yield {'kind': '用户认可的做法' if useful else '用户指出的问题或改进点',
               'method': method, 'statement': sentence, 'evidence': sentence, 'reason': None, 'day': None}


def repeated_methods(observations):
    groups = {}
    for observation, source in observations:
        method = observation['method']
        if not 3 <= len(method) <= 100:
            continue
        key = practice_key(method)
        group = groups.setdefault(key, {'support': {}, 'exceptions': {}})
        field = 'support' if observation['kind'] == '用户认可的做法' else 'exceptions'
        entry = source | {'quote': observation['statement']}
        if source['work'] not in group[field]:
            group[field][source['work']] = entry
            if field == 'support' and ('first' not in group or source['message'] < group['first']):
                group.update(first=source['message'], method=method)
    result = []
    for (slot, value), group in groups.items():
        support = list(group['support'].values())
        if len({item['task'] for item in support}) < 2:
            continue
        exceptions = list(group['exceptions'].values())
        if slot:
            for (other_slot, other_value), other in groups.items():
                if other_slot == slot and value != other_value and other['support']:
                    source = min(other['support'].values(), key=lambda item: item['message'])
                    exceptions.append(dict(source, alternative=other['method']))
        result.append(dict(method=group['method'], support=support, exceptions=exceptions))
    return sorted(result, key=lambda group: -len(group['support']))


def needs_condition(group, rule):
    if not group['exceptions']:
        return False
    if not rule or not rule.strip():
        return True
    key = practice_key(rule)
    if key[0] or key == practice_key(group['method']):
        return True
    # 仅改写原要求、换一个取值或回复“好的”都没有说明适用范围。
    return not re.search(r'(?:如果|除非|仅限|只在|仅在|针对|涉及|适用于|用于|面向|仅供|遇到|凡是).+|'
                         r'.{2,}(?:的时候|时(?!区|间|长|限|效)[，, ]?|情况下|场景下|期间|才用|才需要).+', rule.strip())
