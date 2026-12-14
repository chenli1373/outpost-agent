"""在已授权的个人记忆中为本轮选取资料。"""
import json
import re
import time
import unicodedata

from ..domain.preference import FILE_FORMAT
from .retrieval import search_terms

_CORE = re.compile(r'叫我|称呼|昵称|喊我|叫法|回复|回答|语气|简短|简洁|分点|先给结论|措辞|(?:交流|沟通|默认|对话)语言|(?:用|使用)(?:中文|英文|汉语|英语)|不得|禁止|不要|必须|不能|只允许|不接受')
_TOPICS = (
    r'爱好|喜欢|兴趣|热爱|偏爱', r'职业|从事|专业|工作领域|研究方向|擅长',
    r'起床|早起', r'睡觉|入睡|就寝|睡下', r'休息', r'工作日', r'周末|双休日|周六周日|星期六星期日', r'时区',
    r'长期|目标|志向|理想',
    r'比较|对比|区别|差异|异同|优缺点|优劣|利弊', r'总结|概括|摘要|提炼|归纳|要点',
    r'翻译|翻成|译成|译为|译文', r'润色|改写|改稿|修改措辞', r'讲解|解释|说明原理|通俗易懂',
    r'姓名|名字|叫什么', r'单位|度量衡', FILE_FORMAT,
)
_GREETING = re.compile(r'(?:你好呀?|您好|早上好|下午好|晚上好|早安|晚安|嗨|在吗|hello|hi|谢谢|多谢|再见)[？?！!。~～ ]*', re.I)
_NOISE = {'类型', '格式', '我的', '什么', '的是', '我最', '一个', '你能', '知道', '记得', '请问', '帮我', '告诉', '诉我', '平时', '通常', '常用', '经常', '一般', '惯用', '不知', '道就', '只说', '我有'}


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


def select_memories(rows, query, *, proactive=False, limit=2400, diagnostics=None):
    """按重要性选择，再以低优先级在前的顺序交给上下文裁剪。"""
    stats = dict(limit_bytes=limit, unrelated=0, weaker=0, duplicate=0, budget=0)
    query = _normalize(query)
    # 避免将‘几点开会’和‘八点开门’中跨词的‘点开’视作相关证据。
    terms = search_terms(query.replace('几点', ' ')) - _NOISE
    identifiers = {token for token in _IDENTIFIER.findall(query) if len(token) >= 2}
    greeting = bool(_GREETING.fullmatch(query))
    topics = [pattern for pattern in _TOPICS if re.search(pattern, query)]
    if '作息' in query:
        topics.append(r'作息|起床|早起|睡觉|入睡|就寝|睡下')
    cutoff = time.time() - 90 * 86400
    ranked = []
    strongest = 0
    for row in rows:
        text = _normalize(row['value'])
        condition = _condition(text)
        if condition and not (condition in query or terms & (search_terms(condition) - _NOISE)
                              or any(re.search(pattern, condition) for pattern in topics)):
            stats['unrelated'] += 1
            continue
        core = bool(_CORE.search(text)) and not condition
        if greeting and not core:
            stats['unrelated'] += 1
            continue
        exact = bool((text and text in query) or (len(query) >= 2 and query in text)
                     or (identifiers and identifiers.intersection(_IDENTIFIER.findall(text))))
        overlap = len(terms & search_terms(text))
        topic = any(re.search(pattern, text) for pattern in topics)
        if FILE_FORMAT in topics and re.search(FILE_FORMAT, text):
            overlap += 1
        if not (core or exact or overlap or topic or proactive and re.search(_TOPICS[0], text)):
            # 保留旧版显式配置的简短偏好，避免丢失自定义键的用途。
            if row['key'].startswith('natural_') or len(text) > 80:
                stats['unrelated'] += 1
                continue
        strongest = max(strongest, overlap)
        direct = exact or overlap > 0
        # 只在弱关联时降低旧来源的优先级。明确更正和未知时间保持原排序。
        older = (not (direct or core or condition or row.get('replaced_id'))
                 and (row.get('source_ticket') is not None or row.get('source_batch') is not None)
                 and row.get('recorded_at') is not None and row['recorded_at'] < cutoff)
        rank = (exact, overlap, core, topic, row['scope'] == 'channel:wechat', not older, row['id'])
        ranked.append((rank, row, core and not direct, topic and not direct))
    selected, seen = [], set()
    core_remaining = limit // 2
    indirect = 0
    for rank, row, ambient, weak in sorted(ranked, reverse=True):
        exact, overlap, core = rank[:3]
        if ((not (core or exact) and strongest >= 3 and overlap * 2 < strongest)
                or (weak and indirect >= 3)):
            if weak and indirect >= 3 and not rank[-2]:
                stats['older'] = stats.get('older', 0) + 1
            else:
                stats['weaker'] += 1
            continue
        if limit < 30:
            stats['budget'] += 1
            continue
        key = _normalize(row['value'])
        cost = len(json.dumps({'key': row['key'], 'content': row['value'], '范围': '微信专用'}, ensure_ascii=False).encode()) + 2
        if key in seen:
            stats['duplicate'] += 1
            continue
        if cost > limit or (ambient and cost > core_remaining):
            stats['budget'] += 1
            continue
        if ambient:
            core_remaining -= cost
        if weak:
            indirect += 1
        seen.add(key)
        selected.append(row)
        limit -= cost
    if diagnostics is not None:
        diagnostics.update(stats)
    return selected[::-1]
