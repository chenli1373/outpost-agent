"""从用户原话即时回查工作事件，不把助手建议或计划当成用户决定。"""
from datetime import datetime, timedelta
import re

from .preference import practice_key

_STATEMENT = re.compile(r'^(?:(今天|昨天|前天)[，, ]*)?(?:我(?:们)?(?:当时)?|当时)?(?:最终|最后|已经|已)?'
                        r'(决定(?:了)?|确定采用|选定了?|选择了|就用|就按|改用|改为|取消了|撤销了|完成了|解决了|确认通过|反馈[：:])(.+)$')
_UNCERTAIN = re.compile(r'如果|假设|假如|要是|比如|例如|可能|也许|打算|建议|准备|还没|尚未|听说|据说|你说|有人说|我说过|原话|[“”「」`]|完成了?后|解决了?后|完成了?再|后再|让我|叫我|劝我|帮我选|要不要|是否|能否|怎么|哪些|什么|[?？]|[吗呢吧]$')


_PROGRESS = re.compile(r'^(?:我(?:们)?)?(?:已(?:经)?(?:完成|解决|确认|核对完|处理完)|完成了|解决了|进度[：:])(.+)$|'
                       r'^(.+?)(?:我(?:们)?)?(?:已经|已)(?:完成|解决|确认|定稿|核实|通过|处理完|(?:[订做写办选排定改]|准备|安排|整理|核对)好)(?:了)?$')
_CHOICE = re.compile(r'^(?:[^，,。？?]{1,24}?)?我(?:们)?(?:最终|决定|确定)?选择?(?:了)?(?:方案|选项|第)[一二三四五六七八九十0-9A-Za-z]+(?:个|项|种|套)?(?:方案)?$')


def progress_subject(part):
    if not _UNCERTAIN.search(part) and (match := _PROGRESS.fullmatch(part)):
        return match[1] or match[2]


def explicit_choice(part):
    return not _UNCERTAIN.search(part) and bool(_CHOICE.fullmatch(part))


def events_from_statement(content, created_at):
    recorded = datetime.fromisoformat(created_at) if created_at else None
    for sentence in re.findall(r'[^。！？!?；;\n]+[？?]?', content):
        sentence = sentence.strip()
        if not sentence or len(sentence) > 400 or re.search(r'如果|假设|假如|要是|比如|例如|[？?“”「」`]', sentence):
            continue
        # 保留归因结构；普通并列分句的未定事项不能抹掉另一项已报告的进度。
        parts = re.split(r'，|(?<!\d),|,(?!\d)', sentence)
        if len(parts) > 1 and not re.search(r'因为|原因是|理由是', sentence):
            if not re.match(r'(?:建议|听说|据说|有人说|你说|假定|比如)', sentence):
                for part in parts:
                    yield from events_from_statement(part, created_at)
            continue
        if _UNCERTAIN.search(sentence):
            continue
        prefix = re.fullmatch(r'因为(.+?)[，,](?:所以)?(.+)', sentence)
        statement = prefix[2] if prefix else sentence
        match = _STATEMENT.fullmatch(statement)
        if not match and (progress_subject(statement) or explicit_choice(statement)):
            yield dict(kind='用户决定' if explicit_choice(statement) else '用户报告的结果',
                       statement=statement, reason=prefix[1] if prefix else None, day=None, evidence=sentence)
            continue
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
