"""工作标题和显示用材料范围。"""
import re
from unicodedata import normalize

from .preference import one_off_feedback


def title_key(title):
    return re.sub(r'[\s的「」“”《》]', '', normalize('NFKC', title).casefold())


def uses_current_directory(text):
    """仅当原话明确以当前目录为资料来源时，复用目录引用。"""
    text = re.sub(r'(?:不要|别|不用)(?:修改|动|改动|改|覆盖)(?:原件|原文件)', '', text)
    if re.search(r'(?:存到|放到|保存到|生成到|导出到|写入|输出到|存入|存放在)(?:这个|本|当前)(?:文件夹|目录)|别(?:看|读|扫|查|列|打开|访问)|不要|不用|无需|禁止|不许|仅限|只读|只看|只用|假设|如果|[“”「」`]', text):
        return False
    return bool(re.search(r'(?:当前|这个|本)(?:目录|文件夹)(?:里|下|中|内)(?:面|边)?(?:的|有|找|查|搜|读|看|列|哪些|所有|全部|[^，,。！？\n]{1,24}的)', text))


def answer_from_history(text):
    """在原任务里明确追问已有结果，且只要口头回答时，不申请工具。"""
    if not re.search(r'刚才|刚刚|上面|之前|刚算|上一步|上一条|前面|刚写|刚做|刚整理', text):
        return False
    text = re.sub(r'(?:不再|不用|不必|不要|别|无需)(?:再)?(?:读|写|生成|保存|导出|创建)(?:成)?文件', '', text)
    if re.search(r'文件|收件箱|附件|收到|发给|读取|重查|重算|重新|联网|搜索|检索|查一下|保存|写入|导出|上传|改成|修改|链接|https?://|@|[.][a-zA-Z]', text):
        return False
    return bool(re.search(r'(?<!不)(?<!不要)(?<!别)(?:只|仅)(?:需|要)?(?:回复|回答|说|告诉我|给我)(?:数字|结果|答案|结论|一句话|文字)', text))


def decision_evidence(text):
    """选择原话只证明方案偏好，不授予执行、共享或工具权限。"""
    return bool(re.search('选|定|按|用|同意|采纳|就这个', text)
                and not re.search('不要|不选|不同意|不采用|没选|不确定|假如|如果|要是|[？?]', text))


_ORDINAL = r'(?:[一二三四五六七八九十]|[0-9]+|[A-Za-z])'
_SELECTED = re.compile(rf'(?:方案|选项|第|选|用|按)\s*({_ORDINAL})(?![a-zA-Z0-9一二三四五六七八九十])')
_OPTION = re.compile(rf'^[*# >-]*(?:(?:方案|选项|第)\s*)?({_ORDINAL})(?:[个种项])?(?=[\s、.．:：)）*]|$)')


def _ordinal(value):
    digits = '一二三四五六七八九十'
    return str(digits.index(value) + 1) if value in digits else value.upper()


def selected_title(decision, option):
    """主会话派发及后台摘要用同一标准核对选项，只引用标题，不扩大同意范围。"""
    if not decision_evidence(decision):
        return None
    title = re.split(r'[。；，｜|\n]', option, maxsplit=1)[0].strip()
    choice = _OPTION.match(normalize('NFKC', title))
    requested = {_ordinal(value) for value in _SELECTED.findall(normalize('NFKC', decision))}
    if requested and (not choice or requested != {_ordinal(choice[1])}):
        return None
    label, separator, _ = title.partition('：')
    if separator and not choice:
        title = label.strip()
    return title or None


def numbered_choice(text, proposal):
    """只消解紧邻回复中有唯一明确编号的选择，不据此判断意图或发起工作。"""
    decision = re.split(r'[。，,；！\n]', text, 1)[0].strip()
    if not re.fullmatch(rf'(?:我|那|还是|就|决定|确定|最终)*(?:选择?|用|按|采用)(?:方案|选项|第)?'
                        rf'\s*{_ORDINAL}(?:个|项|种|套)?(?:方案)?(?:吧|了)?', decision):
        return None
    if '```' in proposal or '~~~' in proposal:
        return None
    options = {}
    for line in proposal.splitlines():
        label = _OPTION.match(normalize('NFKC', line))
        if label:
            index = _ordinal(label[1])
            if index in options:
                return None
            options[index] = line.strip()
    if len(options) < 2:
        return None
    titles = [title for option in options.values() if (title := selected_title(decision, option))]
    if len(titles) == 1 and 2 <= len(titles[0]) <= 120:
        return decision, titles[0]


# 这只用于选取同一主题下可供核对的历史原话，不推断长期个人记忆或任何授权。
_STANDING = re.compile(r'我(?:们)?(?:习惯|偏好)|默认|一律|长期|始终|今后|以后|从现在起|'
                       r'每(?:一)?(?:次|份|篇|期|版|轮|周|月|年|天|回|批)|直到.+(?:结束|完成|为止)|'
                       r'(?:仍|还|尚|一直)(?:然)?(?:没有|未|没)(?:完成|做完|解决|结束)')


def standing_statements(text):
    """保留句内的条件和例外，不拼接片段，不把问题或一次性要求升级为惯例。"""
    for part in re.findall(r'[^。！？!?；;\n]+[。！？!?；;\n]?', text):
        part = part.strip()
        if (len(part) <= 512 and _STANDING.search(part) and not one_off_feedback(part)
                and not re.search(r'[?？]|假设|举例|比如|例如|建议|是否|要不要|能不能|这(?:一)?(?:次|期|轮|份|回|批)破例', part)):
            yield part


def names_discussion(query, title, source):
    """主题必须同时出现在用户讨论和当前原文，不能仅凭助手标题、通用后缀或相似字词匹配。"""
    query, title, source = map(title_key, (query, title, source))
    for size in range(len(title), 3, -1):
        topic = title[:size]
        if topic in source:
            return topic in query
    return False


_USER_BOUNDARY = re.compile(r'(?<=[。！？，；])')


def evidence_chunk(text, offset, limit):
    """不在一条证据内部截断；没有安全边界时保留原文等待处理。"""
    end = offset + limit
    if end >= len(text):
        return text[offset:]
    window = text[offset:end]
    boundary = max((match.end() for match in _USER_BOUNDARY.finditer(window)), default=0)
    return window[:max(boundary, window.rfind('\n') + 1, window.rfind('\r') + 1)]


def evidence_fragments(role, text):
    """整理、提交和重读时用相同的原文边界，不能以子串命中证明更正前的陈述。"""
    for line in text.splitlines():
        parts = _USER_BOUNDARY.split(line) if role == 'user' else [line]
        for part in parts:
            if quote := part.strip().rstrip('。，；').strip():
                yield quote


_DECLARATION = re.compile(r'(?:项目|活动|计划|课题|作品|展览|系列)(?:的?名(?:字|称)?)?[，,：: ]*'
                          r'(?:就叫|叫做|叫|取名为?|命名为|定名为|是[「“《])\s*[「“《]?'
                          r'([^，,。；;！？!?\n」”》]{4,48})[」”》]?(?=[，,。；;！!\n]|$)')


def repeated_declaration(prompt, answer, current):
    """首轮明确命名，下一轮再次点名才关联；不从助手生成的标题推导用户意图。"""
    if re.search(r'假设|如果|比如|举例|要是|可能|不叫|另一个|同名|换个|不要|不是', current):
        return None
    if re.search(r'假设|如果|比如|举例|要是|可能|不叫|别人|同名|[?？]', re.split(r'[。；\n]', prompt)[0]):
        return None
    topics = _DECLARATION.findall(prompt)
    if len(topics) == 1:
        topic = topics[0].strip()
        if len(topic) >= 4 and topic in answer and current.lstrip().startswith(topic):
            return topic
