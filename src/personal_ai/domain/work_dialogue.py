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
