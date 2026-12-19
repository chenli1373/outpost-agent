"""Shared, conservative intent candidate extraction.

The extractor is intentionally not an executor. It produces candidates and
risk hints for a semantic model and policy layer. Natural-language routing
must not be implemented as one large per-channel regular expression.
"""
from __future__ import annotations

from dataclasses import dataclass
import re

from .text_normalization import prepare


@dataclass(frozen=True)
class IntentCandidate:
    domain: str
    action: str
    confidence: float
    candidates: tuple[str, ...]
    has_negation: bool = False
    is_how_to_question: bool = False
    requires_confirmation: bool = False
    reason: str = ''


_NEGATION = re.compile(r"不要|别|不用|无需|不必|不准|禁止|不想|先不|暂不|不要再")
_HOW_TO = re.compile(r"怎么|如何|怎样|能不能教|方法|步骤|是什么意思|会怎样")
_QUERY = re.compile(r"吗|么|呢|是否|是不是|有没有|还在|能否|能不能|可以吗|情况|状态|怎么样|什么情况|正常不正常|好不好")

# Shared control vocabulary. It deliberately describes concepts rather than
# complete sentences; callers still apply the policy gate before execution.
_WECHAT_ACTIONS = {
    'unbind': (r'解绑|解除绑定|取消绑定|取消.{0,8}微信.{0,8}绑定|断开(?:微信)?(?:连接)?|关掉微信连接|不用微信',),
    'bind': (r'绑定|接入|连上|接上|连接(?:一下|到|上)?(?:我的|个人)?微信|重新连接|扫码(?:登录|连接|绑定)',),
    'connection_status': (r'连接状态|绑定状态|接入状态|微信状态|微信情况|是否连|有没有连|是不是连|还连着|连着没|能否收消息|能不能收消息|能否正常收消息|正常收消息|还能收消息|是否能收消息|在线不在线',),
    'sessions': (r'会话列表|可用会话|共享会话|切换会话|有哪些会话|什么会话',),
    'main': (r'(?<!共享)(?<!开放)(?<!分享)(?:切回主|回到主|切回总|回到总|微信.*主会话|微信.*总会话)',),
    'share_main': (r'(?:共享|开放|分享)(?:当前)?总会话|(?:把|将)(?:当前)?总会话(?:共享|开放|分享)给微信|把总会话给微信',),
    'unshare_main': (r'取消(?:共享|开放)(?:当前)?总会话|撤回(?:当前)?总会话共享|停止(?:给|向)?微信共享总会话|取消总会话的微信共享',),
    'share': (r'共享(?:当前|本|这个)?会话|开放(?:当前|本|这个)?会话|把(?:当前|本|这个)?会话给微信',),
    'unshare': (r'取消(?:共享|开放)(?:当前|本|这个)?会话|撤回(?:当前|本|这个)?会话共享|停止微信共享(?:当前|本|这个)?会话',),
    'reports_on': (r'开启|启用|打开', r'(?:定时)?简报.*(?:微信|推送|发送)'),
    'reports_off': (r'关闭|停止|取消', r'(?:定时)?简报.*(?:微信|推送|发送)'),
    'reports': (r'简报', r'投递|推送|发送|记录|状态'),
}

def _has_any(value, patterns):
    return any(re.search(pattern, value) for pattern in patterns)



def candidates(text: str) -> tuple[IntentCandidate, ...]:
    """Return non-authoritative candidates from a user message.

    The original text is never rewritten. Negation and how-to questions are
    explicitly retained because they must prevent accidental execution.
    """
    prepared = prepare(text)
    value = prepared.safe_text
    hints = set(prepared.candidates)
    negated = bool(_NEGATION.search(value))
    how_to = bool(_HOW_TO.search(value))
    query = bool(_QUERY.search(value))
    result: list[IntentCandidate] = []

    if 'wechat' in hints:
        # Prefer the most specific concepts first. A message may contain both
        # “连接” and “状态”; status wins over bind, while explicit unbind wins
        # over every other connection operation.
        ordered = ('unbind', 'connection_status', 'reports_on', 'reports_off', 'reports',
                   'unshare_main', 'share_main', 'unshare', 'share', 'sessions', 'main', 'bind')
        for action in ordered:
            groups = _WECHAT_ACTIONS.get(action, ())
            matched = _has_any(value, groups) if action not in {'reports_on', 'reports_off', 'reports'} else all(_has_any(value, (group,)) for group in groups)
            if not matched:
                continue
            # A connection phrase used as background for another request is
            # not itself a control action: “连接微信后，帮我看看项目”。
            if action == 'bind' and re.search(r'(?:后|之后|以后).{0,40}(?:看看|查看|检查|项目|方案|进度)', value):
                continue
            # Binding must not steal an explicit unbind/cancel request.
            if action == 'bind' and re.search(r'取消|断开|解除|停止|撤回|不用', value):
                continue
            # Explicit negation/how-to text is retained only as a semantic
            # hint for read-only status questions; never turn it into a
            # mutating control candidate.
            if action in {'unbind', 'bind', 'share', 'unshare', 'share_main',
                          'unshare_main', 'reports_on', 'reports_off'} and (negated or how_to):
                # “不用微信了，帮我断开” is an explicit request despite the
                # lexical negation; “不要解绑，我只是想知道怎么解绑” is not.
                explicit_stop = action == 'unbind' and bool(re.search(r'不用微信|不用了.{0,12}(?:断开|解绑|取消)', value))
                if not explicit_stop:
                    continue
            confidence = .90
            if action == 'connection_status':
                confidence = .88 if query or _has_any(value, (r'状态|情况|正常|在线|收消息',)) else .72
            if action in {'bind', 'unbind', 'share', 'unshare', 'share_main', 'unshare_main', 'reports_on', 'reports_off'}:
                confidence = .88 if not negated else .52
            result.append(IntentCandidate(
                'wechat', action, confidence, tuple(sorted(hints)),
                has_negation=negated, is_how_to_question=how_to,
                requires_confirmation=action not in {'connection_status', 'sessions', 'main', 'reports'},
                reason='共享微信控制候选层召回；仍需语义和策略层确认'))
            break

    return tuple(result)


_EXPLICIT_WORK = re.compile(
    r"(?:^|[，,。；;\s])(?:请|帮我|麻烦|现在|接下来)?"
    r"(?:创建(?:一项|一个)?工作|新建(?:一项|一个)?工作|(?:明确)?交办(?:给工作区|到工作区|到当前目录)?|"
    r"(?:明确)?开始(?:按|执行|落实|实施)|按(?:这个|该|上面|刚才的)方案(?:做|执行|落实)|"
    r"执行(?:这个|该|上面|刚才的)?(?:方案|计划|要求)|落实(?:这个|该|上面|刚才的)?(?:方案|计划|要求)|"
    r"实施(?:这个|该|上面|刚才的)?(?:方案|计划|要求))"
)


def should_enable_work_routing(text: str) -> bool:
    """Return whether the main conversation may offer the non-executing work route.

    This is only a capability hint for the model-backed ``route_work`` tool. It
    never creates a task or grants execution authority. Strong negation,
    hypothetical/how-to wording and explicit discussion-only limits suppress
    the hint so ordinary conversation stays ordinary.
    """
    prepared = prepare(text)
    value = prepared.safe_text
    if not value or _NEGATION.search(value) or _HOW_TO.search(value):
        return False
    if re.search(r"(?:先讨论|只讨论|仅讨论|不要创建|不创建|不执行|不要执行|不改(?:代码|文件)|先不做)", value):
        return False
    return bool(_EXPLICIT_WORK.search(value))


def best_safe_control(text: str, *, domain: str, action: str) -> bool:
    """True only for a low-risk, unambiguous candidate.

    This helper is suitable for read-only local controls such as connection
    status. It deliberately rejects negation and how-to questions.
    """
    return any(
        candidate.domain == domain and candidate.action == action
        and not candidate.has_negation and not candidate.is_how_to_question
        and candidate.confidence >= .80
        for candidate in candidates(text)
    )
