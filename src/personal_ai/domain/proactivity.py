"""主动交流的内容边界。手动回复不受主动选题限制。"""
import re
import unicodedata
from datetime import timedelta
from typing import Literal

from .public_lookup import lookup_turn

from pydantic import BaseModel, ConfigDict, Field, model_validator


def topic_key(text: str) -> str:
    normalized = unicodedata.normalize('NFKC', text).casefold()
    return ''.join(c for c in normalized if c.isalnum() or c in '#+')


def mentions_blocked_topic(text: str, topics: set[str]) -> bool:
    if not topics:
        return False
    content = topic_key(text)
    return any(key in content if (key := topic_key(topic)) else topic in text for topic in topics)


def permitted_turns(history, topics, *, lookups=()):
    """禁聊时只保留完整且无命中的轮次。截断或撤回后没有用户来源的答复不能独立成为选题。"""
    turns = []
    for item in history:
        if item['role'] == 'user' or (not topics and item.get('source') == 'proactive'):
            turns.append([])
        if turns:
            turns[-1].append(item)
    return [item for turn in turns
            if turn[0].get('id') not in lookups and not lookup_turn(turn[0]['content'])
            and not asks_proactive_reason(turn[0]['content'])
            and not any(mentions_blocked_topic(row['content'], topics) for row in turn)
            for item in turn]


# 只接收独立的直接表达。引用、疑问、假设和泛泛道别不作为设置变更。
_REST_TODAY = re.compile(
    r'(?:^|[，,。；;！!\n])\s*(?:今天|今晚|今晚上)(?:就)?(?:先)?'
    r'(?:(?:聊)?到这(?:儿|里)?|不聊了|(?:别|不要)(?:再)?(?:主动)?(?:找我聊天|打扰我|发消息))'
    r'(?:了)?(?:吧|啦|哈)?[。！!\s]*$')


def quiet_until(content, now):
    if _REST_TODAY.search(content):
        return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return None


def requires_anchor(item):
    return item['kind'] == 'conversation' and bool(item.get('source_message'))


class Decision(BaseModel):
    """一次调用只评估一个已占用机会；理由只保存枚举，不存模型推理。"""
    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)
    candidate: int = Field(gt=0)
    action: Literal['SEND', 'SKIP', 'DEFER']
    reason: Literal['follow_up', 'interest', 'casual', 'timing', 'repeated', 'resolved', 'weak', 'restricted']
    text: str = Field(default='', max_length=400)
    topic: str = Field(default='', max_length=32)
    intent: Literal['ask', 'share', 'revisit'] | None = None
    minutes: int | None = Field(default=None, ge=15, le=1440)
    # 仅用于核对本轮接续，不作为新偏好或机会写回。
    anchor_quote: str = Field(default='', max_length=80)

    def grounded(self, opportunity):
        if not requires_anchor(opportunity):
            return True
        return (self.reason in {'interest', 'follow_up'} and bool(topic_key(self.anchor_quote))
                and self.anchor_quote in opportunity['anchor']['content'][:800])

    @model_validator(mode='after')
    def consistent(self):
        send = self.action == 'SEND'
        if send and not (topic_key(self.topic) and self.intent):
            raise ValueError('发送必须包含主题和意图')
        if send != bool(self.text) or send != (self.reason in {'follow_up', 'interest', 'casual'}):
            raise ValueError('主动决策与正文不一致')
        if (self.action == 'DEFER') != (self.minutes is not None):
            raise ValueError('只有延后决策需要复核时间')
        return self


def decision_instruction(item):
    window = ('当前在设置允许的日常聊天时段内，不代表用户一定有空。' if item.get('in_chat_window')
              else '当前不在日常聊天时段，优先保持安静。')
    send = '"reason":"casual",'
    grounding = 'reason 按实际选择 follow_up、interest 或 casual。'
    if requires_anchor(item):
        send = '"reason":"interest","anchor_quote":"用户原话连续短语",'
        grounding = ('这次只判断用户是否留下了值得再聊的话头，不是再次回复。先区分仍有下文的事、明确的兴趣与已经结束的一次感受。'
                     '随口吐槽、单次情绪、已回答完的请求本身都不是回访理由。不要补劝、纠正心态、猜测细节或主动给解决办法。'
                     '如果没有独立的接续依据，直接 SKIP，不换话题凑数。仅在 SEND 时增加 anchor_quote 字段，逐字摘录本次原话里'
                     '能表明仍有下文或兴趣的连续短语（最多80字），不能只摘物品名。reason 限 follow_up 或 interest。')
    return (f'你是陪伴聊天助手。{window}现在只是一次交流机会评估，不是必须发消息。候选编号 {item["id"]}，'
            f'类型 {item["kind"]}。判断现在开口是否自然、有新意、值得打扰。'
            'conversation 表示可选接续，experience 表示可能值得回访，casual 表示自由闲聊而非追问旧事。'
            '自由闲聊本身可以有价值，不需要用户先说话或提供偏好。无历史时先想一句具体、有趣、无需回复的分享，再判断是否值得发送；不假装认识用户，不询问个人资料。'
            '尊重用户表明的休息期限，期限内不得发送。不催回复，不接续已结束、取消、重复、禁聊或缺乏依据的话题；没有合适的内容就跳过。'
            '未获回复时不要换词追问。用户刚刚在前台主动分享的新兴趣，即使前台已经正常回答，也不等同于已有主动消息；若没有对应的主动接续记录，可以在合适窗口用新的内容自然延续，但不得重复刚才的回答。没有可靠日期时用“上次”。本轮未读取可靠公开原文时，禁止声称获得实时信息。'
            '只输出一个 JSON 对象，candidate 必须是本次候选编号（整数）。'
            '值得发送时：{"candidate":编号,"action":"SEND",' + send + '"topic":"核心主题","intent":"share","text":"简短自然的中文正文"}。'
            + grounding + 'topic 用不含身份信息的简短主题名，同义词统一。intent 选 ask、share 或 revisit。历史主动消息若已表达过相同意图，换词也应 SKIP，除非用户提供了实质新进展。'
            '时机稍早时：{"candidate":编号,"action":"DEFER","reason":"timing","minutes":60}，'
            'minutes 是 15 到 1440 之间的整数。'
            '不值得发时：{"candidate":编号,"action":"SKIP","reason":"weak"}，'
            'reason 可选 repeated、resolved、weak、restricted。不要输出代码围栏、分析或其他字段。')


def repeated_wording(text, recent):
    """精确与高重合改写本地拦截；低重合的语义重复由同轮主题/意图判断补足。"""
    key = topic_key(text)
    grams = set(zip(key, key[1:]))
    for old in recent:
        previous = topic_key(old)
        if key == previous:
            return True
        if len(grams) >= 6:
            other = set(zip(previous, previous[1:]))
            if 2 * len(grams & other) >= 0.8 * (len(grams) + len(other)):
                return True
    return False


_LESS_OFTEN = re.compile(
    r'(?:^|[，,。；;！!\n])\s*(今天|这几天|最近)?(?:我)?(?:有点|比较|很)?(?:忙|没空)?[，, ]*'
    r'(?:请|先)?(?:少(?:主动)?(?:找我|跟我)(?:聊天|说话|聊聊)?|少(?:发|给我发)(?:点|些)?消息|降低主动聊天频率)'
    r'(?:吧|了|啦)?[。！!\s]*$')


def slower_until(content, now):
    match = _LESS_OFTEN.search(content)
    if match:
        if match[1] == '今天':
            return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return now + timedelta(days=3)
    return None


# 这些是会话级控制，不应交给模型“理解后口头确认”。只匹配明确的
# 主动聊天控制表达，避免把“不要主动聊摄影”误判成整段陪伴暂停。
_PAUSE = re.compile(r'^(?:先|暂时)?(?:别|不要|不必)(?:再)?主动(?:找我|联系我|给我发消息)(?:了|吧)?$')
_RESUME = re.compile(r'^(?:恢复|重新开启|重新开始)(?:一下)?主动(?:聊天|找我|联系我)$')


def proactive_pause_control(content):
    text = unicodedata.normalize('NFKC', (content or '').strip()).rstrip('。！？!?')
    if _PAUSE.fullmatch(text):
        return 'pause'
    if _RESUME.fullmatch(text):
        return 'resume'
    return None


_WHY = r'(?:为什么|怎么|为啥)'
_WHEN = r'(?:上次|刚才|刚刚|现在|这次|那次|这时候|这个时候|突然)'
_WHY_CONTACT = re.compile(
    rf'(?:你)?{_WHEN}?{_WHY}(?:会|要|选择)?{_WHEN}?(?:突然)?主动'
    r'(?:找我(?:聊天|说话)?|联系我|给我发消息|开口|聊天|发消息|提起这个话题)(?:呢|呀|啊|了)?')
_WHY_TOPIC = re.compile(
    rf'(?:你)?{_WHEN}?{_WHY}(?:会|要)?{_WHEN}?(?:主动)?(?:提起?|聊|说)(?:这个|这件事|这些)(?:话题)?(?:呢|呀|啊)?')


def asks_proactive_reason(content, *, adjacent=True):
    """省略主动对象的问句仅在紧邻主动消息时可作解释请求。"""
    text = unicodedata.normalize('NFKC', content.strip()).rstrip('。!?')
    return bool(_WHY_CONTACT.fullmatch(text) or adjacent and _WHY_TOPIC.fullmatch(text))
