"""主动交流的内容边界。手动回复不受主动选题限制。"""
import unicodedata


def topic_key(text: str) -> str:
    normalized = unicodedata.normalize('NFKC', text).casefold()
    return ''.join(c for c in normalized if c.isalnum() or c in '#+')


def mentions_blocked_topic(text: str, topics: set[str]) -> bool:
    if not topics:
        return False
    content = topic_key(text)
    return any(key in content if (key := topic_key(topic)) else topic in text for topic in topics)


def permitted_turns(history, topics):
    """禁聊时只保留完整且无命中的轮次。截断或撤回后没有用户来源的答复不能独立成为选题。"""
    if not topics:
        return history
    turns = []
    for item in history:
        if item['role'] == 'user':
            turns.append([])
        if turns:
            turns[-1].append(item)
    return [item for turn in turns
            if not any(mentions_blocked_topic(row['content'], topics) for row in turn)
            for item in turn]
