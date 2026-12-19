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
_QUERY = re.compile(r"吗|么|呢|是否|是不是|有没有|还在|能否|能不能|可以吗|情况|状态|怎么样|什么情况")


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
        if ('unbind' in hints and not how_to
                and re.search(r"解绑|断开|断掉|取消连接|关掉", value)):
            result.append(IntentCandidate(
                'wechat', 'unbind', .90 if not negated else .55, tuple(sorted(hints)),
                has_negation=negated, is_how_to_question=how_to, requires_confirmation=True,
                reason='出现解除连接表达，但仍需结合否定和语义确认'))
        if ('bind' in hints and not how_to and not negated
                and re.search(r"绑定|接入|接上|重新连接", value)):
            result.append(IntentCandidate(
                'wechat', 'bind', .88, tuple(sorted(hints)), requires_confirmation=True,
                reason='出现明确的连接表达'))
        if ('connection' in hints or 'status' in hints) and not re.search(
                r"解绑|断开|断掉|取消连接|关掉|绑定|接入|接上|重新连接", value):
            result.append(IntentCandidate(
                'wechat', 'connection_status', .86 if query else .68,
                tuple(sorted(hints)), has_negation=negated, is_how_to_question=how_to,
                reason='出现微信对象和连接状态询问'))

    return tuple(result)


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
