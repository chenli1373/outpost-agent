"""跨入口共享的高确定性意图识别。

这里只处理可以由规则可靠确定的动作和限制。它不定位文件、不授予权限，
也不代替后续的模型候选判断。
"""
from dataclasses import dataclass
import re

from .text_normalization import prepare


@dataclass(frozen=True)
class Intent:
    action: str
    prohibitions: tuple[str, ...] = ()
    output_exclusions: tuple[str, ...] = ()
    source: str | None = None
    evidence: tuple[str, ...] = ()
    goal: str = ''
    output: str | None = None
    delivery: str | None = None
    time_expression: str | None = None
    confidence: str = 'low'
    path: str = 'rules'
    missing: tuple[str, ...] = ()
    delivery_query: bool = False
    artifact_query: bool = False
    background_query: bool = False
    background_recovery: bool = False
    background_restart: bool = False
    raw_text: str = ''
    safe_text: str = ''
    candidates: tuple[str, ...] = ()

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
    prepared = prepare(text)
    text = prepared.safe_text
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
    source_match = re.search(r'(微信|电脑)(?:上|里)?(?:发来|收到|传来|放进|里的)', text)
    if source_match:
        source = source_match.group(1)
    else:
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
    output = None
    if re.search(r'(?:只|仅仅?)?(?:告诉我|回复我|说一下|回答)', text):
        output = 'message'
    elif re.search(r'(?:生成|写成|导出|保存|做成).{0,8}(?:文件|表格|文档|报告)', text):
        output = 'file'
    delivery = None
    if re.search(r'(?:发给我|发到微信|通过微信|微信里|回传)', text):
        delivery = 'wechat'
    elif re.search(r'(?:只在本机|本地留存|保存到电脑)', text):
        delivery = 'local'
    time_match = re.search(r'(今天|明天|后天|现在|马上|稍后|每(?:天|周|月)|[0-9一二三四五六七八九十]+(?:分钟|小时|天)后)', text)
    time_expression = time_match.group(0) if time_match else None
    delivery_query = bool(re.search(
        r'(?:有没有|是否|到底有没有).{0,8}(?:发出去|送达|收到)|'
        r'(?:结果|文件|消息).{0,8}(?:发出去|送达|收到没有|有没有收到)|为什么(?:还)?没收到', text))
    artifact_query = bool(re.search(
        r'(?:结果|文件|产物|报告).{0,8}(?:在哪|在哪里|放哪|保存到哪)|保存在哪里', text))
    background_query = bool(re.search(
        r'后台|系统后台|后台任务|后台服务|提醒.*(?:没来|未到|没有)|(?:没来|未到|没有).*提醒|'
        r'结果.*(?:没收到|未收到|没有收到)|有没有.*失败', text))
    background_recovery = bool(background_query and re.search(
        r'提醒.*(?:没来|未到|没有)|(?:没来|未到|没有).*提醒|结果.*(?:没收到|未收到|没有收到)|有没有.*失败', text))
    background_restart = bool(
        not re.search(r'不要|别|不用|无需|不必', text) and
        re.search(r'(?:恢复|重新启动|重启)(?:一下)?(?:后台|后台任务|后台服务)', text))
    missing = ()
    if action == 'work' and not has_action and not has_query:
        missing = ('具体要做什么',)
    confidence = 'high' if action in {'hold', 'history'} or has_action and (len(prohibitions) + len(exclusions) > 0 or len(clauses) == 1) else 'medium' if action == 'work' else 'low'
    goal = positive_text.strip(' ，,。！？!?')
    return Intent(action, tuple(dict.fromkeys(prohibitions)), tuple(dict.fromkeys(exclusions)),
                  source, tuple(evidence), goal, output, delivery, time_expression,
                  confidence, 'rules', missing, delivery_query, artifact_query,
                  background_query, background_recovery, background_restart,
                  prepared.raw_text, prepared.safe_text, prepared.candidates)
