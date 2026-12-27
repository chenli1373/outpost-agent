"""聊天上下文的本地选择。保留原记录，只调整当前请求。"""
import re


_ANCHOR = re.compile(r'[「“《"]([^」”》"\n]{2,64})[」”》"]|(?<![a-zA-Z0-9])([A-Za-z0-9][A-Za-z0-9_.-]{1,63})(?![a-zA-Z0-9])')


def anchors(query):
    if len(query) > 600:
        return ()
    return tuple(dict.fromkeys((a or b).lower() for a, b in _ANCHOR.findall(query)))[:8]


_TOPIC_STOP = {
    '之前', '刚才', '现在', '最近', '那个', '这个', '一篇', '一份', '一个', '几个',
    '故事', '文章', '任务', '工作', '事情', '结果', '状态', '进度', '版本', '内容',
    '看看', '查看', '查下', '查一下', '帮我', '请帮', '写完', '做好', '完成',
    '不要', '继续', '修改', '改一下', '分别', '各自', '有没有', '是否',
}
_TOPIC_EDGE = set('的了呢吗吧啊那这和与或把被对在从是有没将要很都也再个篇我写看查做完好新任怎么')


def topic_terms(text):
    """提取用于历史主题检索的保守词片段，不用于任务选择或执行。"""
    text = str(text or '')
    found = set()
    for run in re.findall(r'[一-鿿]{2,}', text):
        for size in (2, 3, 4):
            found.update(run[index:index + size] for index in range(len(run) - size + 1))
    found.update(re.findall(r'(?<![a-z0-9])([a-z][a-z0-9_.-]{2,})', text.casefold()))
    return {term for term in found
            if term not in _TOPIC_STOP
            and not any(word in term for word in _TOPIC_STOP)
            and not any(char in _TOPIC_EDGE for char in term)}


def has_distinct_work_topic(query, titles):
    """判断当前输入是否包含一个相对少见的、已登记工作主题。

    这只控制历史检索范围，不能选择任务、改变路由或授权操作。常见功能词和
    工作管理词不会触发收窄，避免把所有旧工作带入上下文。
    """
    if len(query) > 600:
        return False
    wanted = topic_terms(query)
    if not wanted:
        return False
    frequency = {term: 0 for term in wanted}
    count = 0
    for title in titles:
        count += 1
        for term in wanted & topic_terms(str(title or '')[:160]):
            frequency[term] += 1
    return count >= 8 and any(0 < hits <= min(6, max(2, count // 5))
                              for hits in frequency.values())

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
