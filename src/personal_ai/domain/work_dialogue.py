"""提取总会话里的工作切换。只拆出完整的状态短句，保留后续请求及其限制。"""
from dataclasses import dataclass
import re
from unicodedata import normalize


@dataclass(frozen=True)
class WorkTurn:
    action: str = ''
    previous: str = ''
    reason: str = ''
    target: str = ''
    mode: str = ''
    offset: int = 0
    has_request: bool = False


def title_key(title):
    return re.sub(r'[\s的「」“”《》]', '', normalize('NFKC', title).casefold())


_SEPARATOR = re.compile(r'[，,。；;！!\n]+\s*')
_STATUS = re.compile(
    r'(?P<subject>[^，,。；;！？?\n]{0,48}?)(?:今天|现在)?(?:就)?'
    r'(?P<state>先放一放|先放一下|先搁置|暂时搁置|先放一边|先不做了|先不改了|先到这里|先这样吧?|'
    r'等我验收|等我确认|等待验收|等待确认|等待条件|可以归档了|已经做完了|做完了|已经完成了|完成了|验收通过了|不做了|取消了)')
_TARGET = re.compile(
    r'^(?:我们|请|麻烦|帮我|咱们|今天|现在|接下来|然后|再|先)*'
    r'(?P<verb>切回|回到|继续讨论|继续修改|继续做|接着聊|接着做|重新打开|恢复工作|继续|'
    r'上次那个|之前那个|上次的|之前的|另外讨论|另一个任务[：:]|新工作[：:]|讨论|聊聊|谈谈|说说|准备|处理|做)'
    r'\s*(?P<title>[^，,。；;！？?\n]{1,64})$')
_CURRENT = {'', '这个', '这项', '这一项', '这个任务', '这件事', '这项工作', '当前工作', '当前任务'}


def _clause(text, start):
    boundary = _SEPARATOR.search(text, start)
    if boundary:
        return text[start:boundary.start()].strip(), boundary.end()
    return text[start:].strip(), len(text)


def parse_turn(text):
    head, end = _clause(text, 0)
    status = _STATUS.fullmatch(head)
    action = previous = reason = ''
    offset = 0
    if status:
        previous = status['subject'].strip()
        if previous in _CURRENT:
            previous = ''
        elif re.search(r'如果|假如|要是|比如|是否|是不是|没有|还没|不要|不能|不算|别|怎么|为什么|说|以为|可能|好像', previous):
            return None
        state = status['state']
        if state.startswith('等'):
            action = 'review' if '验收' in state or '确认' in state else 'wait'
        elif state.startswith(('先', '暂')):
            action = 'hold'
        elif state in ('不做了', '取消了'):
            action = 'cancel_item'
        else:
            action = 'finish'
        offset = end
        head, end = _clause(text, offset)
        if action in ('hold', 'review', 'wait') and re.fullmatch(
                r'(?:明天|后天|下周|晚点|过两天|回头|之后|以后|等到?|等我)[^？?！!]{0,80}', head):
            reason = head
            offset = end
            head, end = _clause(text, offset)
        if reason and re.search('不要|禁止|不能|只允许|不许|别|不执行|帮我|切回|继续讨论', reason):
            return None
        if not head:
            # 单独的具名状态陈述可能描述一个子步骤，交由已知事项名称核实。
            return WorkTurn(action, previous, reason) if not previous or action in ('hold', 'review', 'wait') else None
    if head in ('对了', '另外', '还有', '接下来', '那就'):
        offset = end
        head, end = _clause(text, offset)
    if action and (request := re.fullmatch(
            r'(?:现在|今天|接下来|先|请|麻烦)*(?:帮我|替我|给我)(?:先)?(?:整理|准备|修改|写|制作|安排|规划|分析|核对)(.{1,48})', head)):
        return WorkTurn(action, previous, reason, request[1].strip(), 'start', offset, True)
    if action and (order := re.fullmatch(r'(?:今天|现在|接下来)?(?:先)?把(.{1,48}?)(?:做完|弄完|改完|写完|完成)', head)):
        return WorkTurn(action, previous, reason, order[1].strip(), 'start', offset, True)
    target = _TARGET.fullmatch(head)
    if not target:
        return None
    verb = target['verb']
    title = target['title'].strip()
    if not title_key(title) or title in ('正题', '主题', '刚才的话题', '一下', '当前工作', '当前任务', '之前的工作', '上次的工作'):
        return None
    resume = verb.startswith(('切回', '回到', '继续', '接着', '重新打开', '恢复', '上次', '之前'))
    if not action and not resume:
        return None
    if not action and verb in ('继续', '继续做', '接着做', '继续修改'):
        return WorkTurn(target=title, mode='known', has_request=True)
    if not action and verb.startswith(('上次', '之前')):
        revise = re.fullmatch(r'(.{1,40}?)(?:还要|需要|想|再|还得)(?:再)?(?:改|修改|完善|调整|补充)(?:一下|下|一版)?', title)
        if revise:
            return WorkTurn(target=revise[1], mode='known', has_request=True)
        if not re.match(r'(?:请|麻烦|帮我|我们|你)*(?:再|继续|接着)?(?:改|修改|完善|调整|补充|接着做)', text[end:]):
            return None
    if not action and not text[end:] and verb in ('切回', '重新打开', '恢复工作'):
        return None
    if title.startswith(('上一', '上个')) and '会话' in title:
        return None
    if resume:
        title = re.sub(r'^(?:之前的|上次的|上次那个|之前那个)', '', title)
    if not title_key(title):
        return None
    return WorkTurn(action, previous, reason, title, 'resume' if resume else 'start', offset,
                    bool(text[end:].strip()) or verb in ('继续修改', '继续做', '接着做', '做', '处理', '准备'))
