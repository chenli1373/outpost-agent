"""在已授权的个人记忆中为本轮选取资料。"""
import re
import time
import unicodedata

from ..domain.preference import FILE_FORMAT
from .profile import context_subject
from .retrieval import search_terms
from ..runtime.context.token_estimate import ESTIMATOR_NAME, estimate_json_tokens

_CORE = re.compile(r'叫我|称呼|昵称|喊我|叫法|回复|回答|语气|简短|简洁|分点|先给结论|措辞|(?:交流|沟通|默认|对话)语言|(?:用|使用)(?:中文|英文|汉语|英语)|不得|禁止|不要|必须|不能|只允许|不接受')
_TOPICS = (
    r'爱好|喜欢|兴趣|热爱|偏爱', r'职业|从事|专业|工作领域|研究方向|擅长',
    r'起床|早起', r'睡觉|入睡|就寝|睡下', r'休息', r'工作日', r'周末|双休日|周六周日|星期六星期日', r'时区',
    r'长期|目标|志向|理想',
    r'比较|对比|区别|差别|差异|异同|优缺点|优劣|利弊', r'总结|概括|摘要|提炼|归纳|要点',
    r'翻译|翻成|译成|译为|译文', r'润色|改写|改稿|修改措辞', r'讲解|解释|说明原理|通俗易懂',
    r'姓名|名字|叫什么', r'单位|度量衡', FILE_FORMAT,
)
# 只对询问本人情况的表达扩展个人事实，避免常识问答带入私人资料。
_PERSONAL_TOPICS = (
    (r'老家|家乡|故乡', r'老家|家乡|故乡'),
    (r'住在哪|住哪|常住|居住|定居|住在什么城市|在哪个城市生活', r'常住|居住|定居|住在'),
    (r'通勤|上班坐|怎么去上班|上班怎么去|交通工具', r'通勤|上班坐|坐.{1,8}上班|交通工具'),
    (r'消遣|如何休闲|休闲活动', r'消遣|休闲活动|业余爱好|兴趣爱好'),
    (r'口味|饮食偏好|饮食习惯', r'口味|饮食偏好|饮食习惯'),
    (r'配色|色调|颜色偏好', r'配色|色调|颜色偏好'),
    *((words, words) for words in (
        r'相片|照片', r'初稿|草稿', r'长文章?|长篇文章',
        r'视频|录像', r'包裹|快递', r'出行方式|交通方式',
    )),
)
_GREETING = re.compile(r'(?:你好呀?|您好|早上好|下午好|晚上好|早安|晚安|嗨|在吗|hello|hi|谢谢|多谢|再见)[？?！!。~～ ]*', re.I)
_NOISE = {'类型', '格式', '我的', '什么', '的是', '我最', '一个', '你能', '知道', '记得', '请问', '帮我', '告诉', '诉我', '平时', '通常', '常用', '经常', '一般', '惯用', '不知', '道就', '只说', '我有', '我出', '的出', '我周', '我每', '每天', '时间', '我在', '我习', '惯在', '习惯', '我想', '想知', '我听', '我写', '喜欢', '时候', '偏爱', '平常'}


def _normalize(text):
    return unicodedata.normalize('NFKC', text).casefold().strip()


_IDENTIFIER = re.compile(r'(?<![a-z0-9])[a-z0-9_-]*[a-z][a-z0-9_-]*(?![a-z0-9])')


_CONDITION = re.compile(
    r'^(?:以后|今后|平时|从现在开始)?(?:请)?(?:当|在|每当)?'
    r'(?:如果(?:我)?(?:问到|提到|讨论)?([^,。;]{2,60})[,;]|([^,。;]{2,60}?)(?:的时候|(?<![平随及临准按有定同小暂当实耗限超])时(?:候)?(?!间|区|长|效|代|刻|差|段|钟|尚|事|薪|序)))')


def _condition(text):
    match = _CONDITION.match(text)
    if not match:
        return ''
    condition = (match[1] or match[2]).strip()
    if re.fullmatch(r'(?:你|你给我|和我|我们)?(?:回答|回复|聊天|沟通|交流|说话|答复)(?:我|问题)?', condition):
        return ''
    return condition


_WEEKDAYS = tuple(r'(?:周|星期|礼拜)' + day for day in (*'一二三四五六', '[日天]'))
_MEALS = ('早饭|早餐', '午饭|午餐', '晚饭|晚餐', '夜宵|宵夜')
_PERIODS = ('清晨|早晨|早上|上午', '中午|正午', '下午', '傍晚|晚上|夜里|夜间')


_RANGES = {group: re.compile(r'(' + '|'.join(group) + r')\s*(?:到|至|[-~—])\s*(' + '|'.join(group) + ')')
           for group in (_WEEKDAYS, _MEALS, _PERIODS)}


def _time_slots(text, group):
    slots = {i for i, pattern in enumerate(group) if re.search(pattern, text)}
    if len(slots) > 1:
        for start, end in _RANGES[group].findall(text):
            first, last = (next(i for i in slots if re.fullmatch(group[i], value)) for value in (start, end))
            slots.update((first + step) % len(group) for step in range((last - first) % len(group) + 1))
    return slots


def _outside_time(text, constraints):
    for group, wanted in constraints:
        actual = _time_slots(text, group)
        if actual and actual.isdisjoint(wanted):
            return True
    return False


def _general_question(query):
    # “帮我介绍”中的“我”是请求接收者，不是问题所指的人。
    subject = re.sub(r'^(?:请你?|麻烦你?)?(?:帮我|给我|告诉我|我想知道|我想了解|我想问问)?', '', query)
    if re.match(r'[我他她]的?(?:朋友|同事|家人|同学|同伴|客户|邻居|室友|同桌)', subject):
        return True
    if re.search(r'我(?:本人|自己|喜欢|最喜欢|常住|住在|的(?:偏好|习惯|爱好))', subject):
        return False
    if re.search(r'是什么意思|什么意思|的意思|如何定义|的定义|我(?:的)?(?:朋友|同事|家人|同学)', subject):
        return True
    if re.match(r'(?:如何|怎样|怎么)(?:自己|养成)', subject) and '我' not in subject:
        return True
    if re.search(r'我|自己|记得|记住|上次|之前|以前|平时|通常|习惯|惯用|常用|喜欢|偏好|提醒', subject):
        return False
    return bool(re.search(r'^(?:什么是|介绍|讲讲|科普|如何)|有什么|有哪些|一般|怎么|几点开|历史|有多少|为什么|是什么原因|的起源|谁发明|的原理|的做法|有几种|的区别|的规则|的标准|的含义|能.{1,12}吗', subject))


def select_memories(rows, query, *, proactive=False, limit=2400, token_budget=None, byte_budget=None, diagnostics=None, reasons=None, recent_matches=None):
    """按重要性选择，再以低优先级在前的顺序交给上下文裁剪。"""
    started = time.perf_counter()
    if byte_budget is None:
        byte_budget = limit
    if token_budget is None:
        token_budget = byte_budget // 3
    if token_budget < 0 or byte_budget < 0:
        raise ValueError('memory budgets must be non-negative')
    limit = byte_budget
    stats = dict(limit_bytes=byte_budget, byte_budget=byte_budget, token_budget=token_budget,
                 estimator=ESTIMATOR_NAME, candidates=0, selected=0, selected_bytes=0,
                 selected_tokens=0,
                 selected_ids=[], unrelated=0, weaker=0, duplicate=0, budget=0, exclusions={})
    def exclude(reason):
        stats['exclusions'][reason] = stats['exclusions'].get(reason, 0) + 1
    query = _normalize(query)
    # 避免将‘几点开会’和‘八点开门’中跨词的‘点开’视作相关证据。
    terms = search_terms(query.replace('几点', ' ')) - _NOISE
    identifiers = {token for token in _IDENTIFIER.findall(query) if len(token) >= 2}
    greeting = bool(_GREETING.fullmatch(query))
    topics = [pattern for pattern in _TOPICS if re.search(pattern, query)]
    general = _general_question(query)
    constraints = [(group, slots) for group in _RANGES if (slots := _time_slots(query, group))]
    if not general and re.search(r'(?<!帮)(?<!给)我(?!们)', query):
        for group, wanted in constraints:
            if group != _PERIODS:
                topics.extend(group[i] for i in sorted(wanted))
        topics.extend(target for trigger, target in _PERSONAL_TOPICS if re.search(trigger, query))
        # “我家的…叫什么”需要匹配所问的对象，不能把所有人的名字都带进来。
        named = re.search(r'我(?:家的?|养的?|的)([\u4e00-\u9fff]{1,8}?)(?:的名字|叫什|叫啥)', query)
        if named:
            noun = re.sub(r'^(.)\1$', r'\1', named[1].replace('猫咪', '猫'))
            topics = [pattern for pattern in topics if pattern != r'姓名|名字|叫什么']
            terms = search_terms(noun)
            topics.append(re.escape(noun) + r'.{0,6}(?:名|叫)')
    # 询问具体偏好时只按对象查找，避免“我喜欢的”本身匹配全部爱好。
    subject = re.search(r'(?:喜欢|偏爱|热爱)(?:的|什么|哪种)([^,。?! ]{2,24}?)'
                        r'(?:是什么|是哪个|有哪些|是哪|[,?。]|$)', query)
    if subject and subject[1] not in ('东西', '事情', '事物', '活动'):
        topics = [pattern for pattern in topics if pattern != _TOPICS[0]]
        terms = search_terms(subject[1]) - _NOISE
    if re.search(r'(?:喜欢|偏爱|热爱)(?!什么|哪些|啥|的|哪种)[^,。?! ]{2,}', query):
        topics = [pattern for pattern in topics if pattern != _TOPICS[0]]
    if '作息' in query:
        topics.append(r'作息|起床|早起|睡觉|入睡|就寝|睡下')
    cutoff = time.time() - 90 * 86400
    recent = None
    ranked = []
    strongest = 0
    for row in rows:
        text = _normalize(row['value'])
        _, subject = context_subject(row['value'])
        if subject and _normalize(subject) not in query:
            stats['unrelated'] += 1
            exclude('subject_mismatch')
            continue
        condition = _condition(text)
        if condition and not (condition in query or terms & (search_terms(condition) - _NOISE)
                              or any(re.search(pattern, condition) for pattern in topics)):
            stats['unrelated'] += 1
            exclude('condition_mismatch')
            continue
        # 历史回查是用户的明确意图：候选已经由 Memory.historical_context
        # 按权限和查询门控筛出，不能再被当前偏好的核心名额挤掉。
        historical = bool(row.get('historical'))
        core = (historical or bool(_CORE.search(text))) and not condition
        if proactive and re.search(r'提醒我|别打扰|主动联系|打扰我', text):
            core = True
        if general and condition and text.startswith('我') and not _CORE.search(text):
            stats['unrelated'] += 1
            exclude('general_question')
            continue
        if not core and (greeting or (general and not condition and row['key'].startswith('natural_'))):
            stats['unrelated'] += 1
            exclude('greeting_or_general')
            continue
        exact = bool((text and text in query) or (len(query) >= 2 and query in text)
                     or (identifiers and identifiers.intersection(_IDENTIFIER.findall(text))))
        keyword = len(terms & search_terms(text))
        overlap = keyword
        topic = any(re.search(pattern, text) for pattern in topics)
        if FILE_FORMAT in topics and re.search(FILE_FORMAT, text):
            overlap += 1
        if not topic and not general and constraints and '我' in query:
            topic = any(group != _PERIODS and not _time_slots(text, group).isdisjoint(wanted)
                        for group, wanted in constraints)
        if not (core or exact or overlap or topic or proactive and re.search(_TOPICS[0], text)):
            # 保留旧版显式配置的简短偏好，避免丢失自定义键的用途。
            if row['key'].startswith('natural_') or len(text) > 80:
                stats['unrelated'] += 1
                exclude('no_relevance')
                continue
        if constraints and not core and _outside_time(text, constraints):
            stats['unrelated'] += 1
            exclude('time_mismatch')
            continue
        strongest = max(strongest, overlap)
        direct = exact or overlap > 0
        # 只在弱关联时降低旧来源的优先级。明确更正和未知时间保持原排序。
        older = (not (direct or core or condition or row.get('replaced_id'))
                 and (row.get('source_ticket') is not None or row.get('source_batch') is not None)
                 and row.get('recorded_at') is not None and row['recorded_at'] < cutoff)
        if older and recent_matches is not None:
            if recent is None:
                recent = recent_matches(cutoff)
            older = row['id'] not in recent
        # 固定记忆只在已经相关时参与排序，不能绕过范围和相关性过滤；
        # 但在同等相关性下优先保留，避免重要约束被普通偏好挤掉。
        # 当前查询命中的主题优先于常驻核心偏好；否则“我喜欢什么”
        # 可能先注入称呼/格式偏好，反而漏掉真正的兴趣记录。
        rank = (exact, overlap, topic, core, bool(row.get('pinned')),
                row['scope'] == 'channel:wechat', not older, row['id'])
        reason = ('historical' if historical else 'condition' if condition else 'exact' if exact else 'keyword' if keyword else
                  'topic' if topic else 'core' if core else 'interest' if proactive and re.search(_TOPICS[0], text)
                  else 'legacy')
        ranked.append((rank, row, core and not direct, topic and not direct, reason))
        stats['candidates'] += 1
    selected, seen = [], set()
    core_remaining = limit // 2
    indirect = 0
    for rank, row, ambient, weak, reason in sorted(ranked, reverse=True):
        exact, overlap, topic, core = rank[:4]
        if ((not (core or topic or exact) and strongest >= 3 and overlap * 2 < strongest)
                or (weak and indirect >= 3)):
            if weak and indirect >= 3 and not rank[-2]:
                stats['older'] = stats.get('older', 0) + 1
            else:
                stats['weaker'] += 1
                exclude('weaker_than_relevant')
            continue
        if limit < 30:
            stats['budget'] += 1
            exclude('budget_floor')
            continue
        key = _normalize(row['value'])
        byte_cost, token_cost = estimate_json_tokens({'key': row['key'], 'content': row['value'], '范围': '微信专用'})
        # 保留 byte_budget 作为硬安全上限，同时以估算 token 预算作为产品语义上的主预算。
        cost = byte_cost + 2
        token_cost += 1  # JSON 数组中的分隔符和本条记录的边界开销
        if key in seen:
            stats['duplicate'] += 1
            exclude('duplicate')
            continue
        if (cost > limit or token_cost > token_budget
                or (ambient and cost > core_remaining)):
            stats['budget'] += 1
            exclude('budget_tokens' if token_cost > token_budget else 'budget_bytes')
            continue
        if ambient:
            core_remaining -= cost
        if weak:
            indirect += 1
        seen.add(key)
        selected.append(row)
        stats['selected'] += 1
        stats['selected_bytes'] += cost
        stats['selected_tokens'] += token_cost
        if reasons is not None:
            reasons[row['id']] = reason
        limit -= cost
        token_budget -= token_cost
    stats['selected_ids'] = [row['id'] for row in reversed(selected)]
    stats['candidate_reasons'] = {str(row['id']): reason for _, row, _, _, reason in ranked}
    eligible_ids = [row['id'] for _, row, _, _, _ in ranked]
    stats['eligible_ids'] = eligible_ids
    stats['omitted_relevant_ids'] = [number for number in eligible_ids if number not in stats['selected_ids']]
    stats['elapsed_ms'] = round((time.perf_counter() - started) * 1000, 3)
    if diagnostics is not None:
        diagnostics.update(stats)
    return selected[::-1]
