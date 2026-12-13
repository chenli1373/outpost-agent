"""聊天上下文的本地选择。保留原记录，只调整当前请求。"""
import re


_ANCHOR = re.compile(r'[「“《"]([^」”》"\n]{2,64})[」”》"]|(?<![a-zA-Z0-9])([A-Za-z0-9][A-Za-z0-9_.-]{1,63})(?![a-zA-Z0-9])')


def anchors(query):
    if len(query) > 600:
        return ()
    return tuple(dict.fromkeys((a or b).lower() for a, b in _ANCHOR.findall(query)))[:8]


def excerpt(text, terms):
    """引文和编号比首尾截取可靠，保留命中处的邻近原话。"""
    if not terms:
        return text, 0
    lower = text.lower()
    hits = set()
    for term in terms:
        if term not in lower:
            continue
        if term.isascii():
            match = re.search(r'(?<![a-z0-9])' + re.escape(term) + r'(?![a-z0-9])', lower)
            if match:
                hits.add(match.start())
        else:
            hits.add(lower.index(term))
    if not hits or len(text) <= 480:
        return text, len(hits)
    starts = []
    for pos in sorted(hits):
        if not starts or pos >= starts[-1] + 180:
            starts.append(max(0, pos - 65))
    return ' … '.join(text[start:start+230] for start in starts), len(hits)


def recent_start(history, byte_limit):
    # 按原文体积保留最近轮次。用户当前输入与上一轮问答始终一起保留。
    total = 0
    start = len(history)
    for row in reversed(history):
        total += len(row['content'].encode())
        if len(history) - start >= 3 and (total > byte_limit or len(history) - start >= 24):
            break
        start -= 1
    if start and history[start]['role'] == 'assistant':
        # 把被切开的早期问答一同放进摘录，避免整份超长输入重新进入原文窗口。
        start += 1 if len(history) - start > 3 else -1
    return start


def distinct_history(recent, earlier):
    # 重复的短回答可能指向不同问题。只合并同角色的长段落，不合并带附件的消息。
    seen = set()
    kept = []
    for row in reversed(recent):
        text = row['content']
        if len(text) >= 256 and not row.get('image_count'):
            key = row['role'], text
            if key in seen:
                continue
            seen.add(key)
        kept.append(row)
    unique = []
    for item in reversed(earlier):
        text = item.get('text', '')
        if len(text) >= 256 and item.get('kind') in ('用户原话', '助手回复'):
            key = ('user' if item['kind'] == '用户原话' else 'assistant', text)
            if key in seen:
                continue
            seen.add(key)
        unique.append(item)
    return kept[::-1], unique[::-1]


def pressure(history, changed, byte_limit):
    """在本次工作的近 64 条消息中识别过长或反复变更的讨论。"""
    total = sum(len(row['content'].encode()) for row in history)
    if total < byte_limit and len(history) < 24:
        return False
    distinct = set()
    repeat = 0
    changes = 0
    for row in history:
        if row['role'] != 'user':
            continue
        text = row['content']
        if len(text) >= 256 and text in distinct:
            repeat += len(text.encode())
        else:
            changes += int(changed(text))
        distinct.add(text)
    return len(history) >= 60 or total - repeat >= 3 * byte_limit or changes >= 4
