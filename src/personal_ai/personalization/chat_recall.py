"""在已授权的个人记忆中为本轮选取资料。"""
import json
import re
import unicodedata

from .retrieval import search_terms

_CORE = re.compile(r'叫我|称呼|昵称|喊我|回复|回答|语气|简短|分点|先给结论|措辞|语言|不得|禁止|不要|必须|不能|只允许|不接受')
_TOPICS = (
    r'爱好|喜欢|兴趣|热爱|偏爱', r'职业|从事|专业|工作领域|研究方向|擅长',
    r'作息|起床|睡觉|休息|工作日|周末|时区', r'长期|目标|志向|理想',
    r'姓名|名字|叫什么', r'单位|度量衡', r'文件格式|文档格式|保存格式',
)
_GREETING = re.compile(r'(?:你好呀?|您好|早上好|下午好|晚上好|早安|晚安|嗨|在吗|hello|hi|谢谢|多谢|再见)[？?！!。~～ ]*', re.I)
_NOISE = {'我的', '什么', '的是', '我最', '一个', '你能', '知道', '记得', '请问', '帮我', '告诉', '诉我', '平时', '不知', '道就', '只说', '我有'}


def _normalize(text):
    return unicodedata.normalize('NFKC', text).casefold().strip()


def select_memories(rows, query, *, proactive=False, limit=2400):
    """按重要性选择，再以低优先级在前的顺序交给上下文裁剪。"""
    query = _normalize(query)
    terms = search_terms(query) - _NOISE
    greeting = bool(_GREETING.fullmatch(query))
    topics = [pattern for pattern in _TOPICS if re.search(pattern, query)]
    ranked = []
    for row in rows:
        text = _normalize(row['value'])
        core = bool(_CORE.search(text))
        exact = bool(text and text in query or len(query) >= 2 and query in text)
        overlap = len(terms & search_terms(text))
        topic = any(re.search(pattern, text) for pattern in topics)
        if greeting and not core:
            continue
        if not (core or exact or overlap or topic or proactive and re.search(_TOPICS[0], text)):
            # 保留旧版显式配置的简短偏好，避免丢失自定义键的用途。
            if row['key'].startswith('natural_') or len(text) > 80:
                continue
        rank = (core, exact, overlap, topic, row['scope'] == 'channel:wechat', row['id'])
        ranked.append((rank, row))
    selected, seen = [], set()
    for _, row in sorted(ranked, reverse=True):
        key = _normalize(row['value'])
        cost = len(json.dumps({'key': row['key'], 'content': row['value'], '范围': '微信专用'}, ensure_ascii=False).encode()) + 2
        if key in seen or cost > limit:
            continue
        seen.add(key)
        selected.append(row)
        limit -= cost
    return selected[::-1]
