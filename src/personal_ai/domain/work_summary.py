"""从有来源的用户陈述生成工作摘要，原聊天和会话内的更正仍是唯一依据。"""
import re

from .preference import one_off_feedback
from .work_dialogue import title_key
from .work_events import explicit_choice, progress_subject


_LIMITS = {'目标': 1, '约束': 6, '已定事项': 4, '用户报告的进度': 4, '未解决': 4, '下一步': 1, '已撤销': 4}
# 同一字段的新值替代旧值，不把不同对象的预算、期限等合并。
_FIELD = re.compile(r'^(.{0,10}?(?:预算|费用|人数|上限|限额|日期|时间|期限|地点|场地|格式|页数|尺寸|语言|数量|字数|代号|版本|交付方式))'
                    r'(?:暂定|原定|定为|为|是|最多|不超过|限制在|[：:]|\s|(?=[0-9A-Za-z周]))(.+)$')
_CHANGE = re.compile(r'^(?:请把|请将|请|把|将)?(.{1,18}?)(?:现在|统一|这次|还是)?(?:改为|改成|换成|调整为|更正为|变更为|更新为|调整到)(.+)$')
_PENDING = re.compile(r'^(?:还需(?:要)?|还差|还缺|缺少|待办|待解决|待确认|遗留问题|卡在|尚未|还没|未完成|未解决|等待)[：:]?(.+)$|^(.+?)(?:还没|尚未|仍未|待|未)(?:完成|解决|确认|核实|定稿|通过|处理)(?:好)?$')
_NEXT = re.compile(r'^(?:下一步(?:是|要)?|接下来(?:要)?|下一项|之后需要)[：:]?(.+)$')
_QUERY = re.compile(r'^(?:请|麻烦|你|帮我|给我|简单|简短|再|先|只|用一句话)*(?:说明|说说|说一下|列出|概括|总结|介绍|复述|回顾|看看|查询|告诉我|确认一下|解释|提醒我|核对一下)')
_QUESTION = re.compile(r'如果|假设|假如|要不要|能否|可否|是否|可能|建议|考虑|比如|例如|打算|好像|怎么|什么|多少|哪里|哪些|了吗|[吗呢么吧]$')


def _statements(text):
    for sentence in re.findall(r'[^。！？!?；;\n]+[。！？!?；;\n]?', text):
        if re.match(r'\s*(?:如果|假设|假如|比如|例如|要是|有人说|你说)', sentence):
            continue
        parts = re.split(r'，|(?<!\d),|,(?!\d)', sentence.rstrip('。！!；;\n'))
        if sentence.endswith(('?', '？')):
            parts.pop()
        for part in parts:
            part = part.strip(' \t-*')
            if part and len(part) <= 120 and not _QUESTION.search(part) and not _QUERY.match(part):
                yield part


def _subject(text):
    return title_key(re.sub(r'^(?:确认|解决|完成|核对|处理|核实|检查|补充|补齐)', '', text.lstrip('了：:')))


def _field_key(field, topic):
    # 只有已核实的当前项目可以省略名称，其他对象的同名字段保持独立。
    field = field.strip()
    if topic and field.startswith(topic):
        scoped = field[len(topic):].removeprefix('的').strip()
        if scoped:
            return scoped
    return field


class WorkSummary:
    def __init__(self, *, retain_all=False, topic=''):
        self.retain_all = retain_all
        self.topic = topic
        self.sections = {name: {} for name in _LIMITS}

    def _store(self, section, key, message, text):
        if section in ('约束', '已定事项'):
            self.sections['已撤销'].pop(key, None)
        entries = self.sections[section]
        entries.pop(key, None)
        entries[key] = {'id': message, 'text': text}
        if not self.retain_all and len(entries) > _LIMITS[section]:
            entries.pop(next(iter(entries)))

    def add(self, message, text):
        for part in _statements(text):
            self._record(message, part)

    def _record(self, message, part):
        key = title_key(part)
        if re.match(r'^(?:目标|目的|本次目标|最终目标|我要|我希望|需要交付)', part):
            self._store('目标', 'goal', message, part)
        elif re.match(r'^(?:请)?帮我', part) and not self.sections['目标']:
            self._store('目标', 'goal', message, part)
        elif match := _NEXT.match(part):
            self._store('下一步', 'next', message, part)
        elif match := _PENDING.match(part):
            subject = _subject(match[1] or match[2])
            self.sections['用户报告的进度'].pop(subject, None)
            self._store('未解决', subject, message, part)
        elif explicit_choice(part) or re.match(r'^(?:已|已经)?(?:决定|确定采用|确认采用|就用|就按|最终选|确定选|采用|选定)', part):
            self._store('已定事项', key, message, part)
        elif progress := progress_subject(part):
            subject = _subject(progress)
            if not subject:
                return
            self.sections['未解决'].pop(subject, None)
            for slot, entry in list(self.sections['下一步'].items()):
                step = _NEXT.match(entry['text'])
                if step and _subject(step[1]) == subject:
                    del self.sections['下一步'][slot]
            self._store('用户报告的进度', subject, message, part)
        elif re.match(r'^(?:不要|不能|禁止|只允许|必须|不得|要求|务必|仅限|只讨论|不执行|不外发|保留|限制|最多|至少|不超过)', part):
            self._store('约束', key, message, part)
        elif match := re.fullmatch(r'(?:取消|撤销|去掉)(.{1,24}?)(?:限制|要求)?', part):
            field = title_key(_field_key(match[1], self.topic))
            if field in self.sections['约束'] or field in self.sections['已定事项']:
                self.sections['约束'].pop(field, None)
                self.sections['已定事项'].pop(field, None)
                self._store('已撤销', field, message, part)
        elif match := _CHANGE.match(part) or _FIELD.match(part):
            field = title_key(_field_key(match[1], self.topic))
            self._store('约束', field, message, part)

    def rows(self, *, include_revoked=False):
        # 交接时早期摘录可能仍含原要求，给模型保留撤销依据。当前清单只列有效事项。
        return [dict(entry, section=name) for name, entries in self.sections.items()
                if include_revoked or name != '已撤销' for entry in entries.values()]


def fact_key(fact):
    """同一事实可有多条原始依据。短选择不能脱离它指向的具体方案归并。"""
    proposal = fact.get('proposal') or {}
    context = proposal.get('id') or (fact['id'] if fact['section'] == '已定事项' else None)
    return fact['section'], fact['text'], context, proposal.get('text')


def compact_facts(facts, query='', limit=18):
    """从完整工作档案投影当前问题需要的摘要。展示顺序不改变事实或来源。"""
    from .conversation_quality import anchors, topic_terms

    latest = {fact_key(fact): i for i, fact in enumerate(facts)}
    indices = sorted(latest.values())
    if len(indices) > limit:
        terms = topic_terms(query[:10000])
        names = anchors(query)
        last = {facts[i]['section']: i for i in indices}

        def rank(i):
            fact = facts[i]
            text = fact['text'] + ' ' + fact.get('proposal', {}).get('text', '')
            matches = terms & topic_terms(text)
            return (sum(name in text.lower() for name in names),
                    sum(len(term) for term in matches), last[fact['section']] == i, i)

        indices = sorted(sorted(indices, key=rank, reverse=True)[:limit])
    return [facts[i] for i in indices]


def consolidate_facts(facts, messages, *, topic=''):
    """只让明确的、无条件的同对象更正替换旧值。保留异议、未决和其他对象。"""
    statements = {m['id']: {part.strip() for part in re.split(r'[。；！\n]', m['text'])}
                  for m in messages if m['role'] == 'user'}
    superseded = set()
    fields = {}
    for i, fact in enumerate(facts):
        text = fact['text']
        if fact['section'] != '约束' or _QUESTION.search(text):
            continue
        change = _CHANGE.fullmatch(text)
        match = change or _FIELD.fullmatch(text)
        if not match:
            continue
        key = _field_key(match[1], topic)
        if (change and text in statements.get(fact['id'], ()) and not one_off_feedback(text)
                and not re.search('如果|除非|仅限|仅在|只在|假设|要是|别|不要|不能|不再|是否|暂时', text)):
            superseded.update(fields.pop(key, ()))
        fields.setdefault(key, []).append(i)
    return [fact for i, fact in enumerate(facts) if i not in superseded]
