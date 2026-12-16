"""跨入口共享的高确定性意图识别。

这里只处理可以由规则可靠确定的动作和限制。它不定位文件、不授予权限，
也不代替后续的模型候选判断。
"""
from dataclasses import dataclass
import re


@dataclass(frozen=True)
class Intent:
    action: str
    prohibitions: tuple[str, ...] = ()
    output_exclusions: tuple[str, ...] = ()
    source: str | None = None
    evidence: tuple[str, ...] = ()

    @property
    def local_only(self):
        return 'upload' in self.prohibitions and 'local_only' in self.prohibitions


_NEGATIVE = re.compile(r'(?:不要|别|不需要|不用|无需|不必|禁止|不准|不想|暂不|先不|先别)')
_ACTION = re.compile(
    r'总结|概括|归纳|提重点|划重点|整理|提炼|提取|分析|汇总|合并|翻译|对比|比较|比对|核对|转换|生成|写成|导出|'
    r'统计|算一下|求和|平均|清洗|去重|修改|改一下|处理|做一下|交办|询问|告诉我|说一下')
_QUERY = re.compile(r'在哪|在哪里|怎么样|如何|什么情况|有结果|进度|历史|状态|有没有|还在吗|多少|总数|结果呢')
_HOLD = re.compile(r'先留着|先放着|先存起来|先不管|先放一边|改天再看|留到以后|先存着|先放一放|暂不处理|暂时不处理|先不(?:用)?处理|先别处理|回头再')


def parse(text: str) -> Intent:
    text = text.strip()
    prohibitions = []
    exclusions = []
    evidence = []

    if re.search(r'(?:不要|别|不用|无需|不必|禁止|不准)(?:再)?(?:上传|发到云端|传到云端|交给云端|联网)', text):
        prohibitions.extend(('upload', 'local_only'))
        evidence.append('禁止上传或云端处理')
    if re.search(r'(?:不要|别|不用|无需|不必|禁止|不准)(?:修改|改动|覆盖|动)(?:原件|原文件|源文件)?', text):
        prohibitions.append('modify_original')
        evidence.append('保留原件')
    if re.search(r'(?:不要|别|不用|无需|不必|禁止|不准)(?:做|生成|写|导出|保存|创建)(?:成|为)?(?:表格|表|文件|文档)', text):
        exclusions.append('file_output')
        evidence.append('不生成文件')
    source = None
    sources = set(re.findall(r'微信|电脑|本机|本地', text))
    if len(sources) == 1:
        source = next(iter(sources))

    clauses = [part.strip() for part in re.split(r'[，,；;]|但是|不过|只是|只要|然后', text) if part.strip()]
    positive_clauses = [part for part in clauses if not _NEGATIVE.search(part)]
    positive_text = ' '.join(positive_clauses)
    has_action = bool(_ACTION.search(positive_text))
    has_query = bool(_QUERY.search(positive_text))
    hold = bool(_HOLD.search(text))
    # 只有“不要修改”这类纯禁止表达才取消动作。
    only_negative = bool(_NEGATIVE.search(text)) and not positive_clauses
    if hold and not has_action:
        action = 'hold'
    elif only_negative:
        action = 'show'
    elif has_action:
        action = 'work'
    elif has_query:
        action = 'history'
    else:
        action = 'show'
    return Intent(action, tuple(dict.fromkeys(prohibitions)), tuple(dict.fromkeys(exclusions)),
                  source, tuple(evidence))
