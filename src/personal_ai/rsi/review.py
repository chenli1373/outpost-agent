"""区分建议和必须修复的问题。保留各流程原有判定和发布条件。"""
from typing import Annotated

from pydantic import Field, StringConstraints


Suggestion = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)]
Suggestions = Annotated[list[Suggestion], Field(max_length=3, default_factory=list, exclude_if=lambda value: not value)]

REVIEW_GUIDANCE = (
    '退回时逐项给出位置、原要求或依据、实际影响和最小修复。先核对上下文，排除已撤回的意见。'
    '确有帮助的可选润色可以单列 suggestions（最多3条，每条不超过240字），不写入 findings。'
    '只有建议时用 pass。明确要求、关键事实或权限问题不能降为建议。无需凑建议。')


def review_decision(verdict, *, suggestions=(), blocked=False):
    """供诊断展示。只有程序检查可以设置 blocked，未知状态不推断通过。"""
    if blocked:
        return 'BLOCKED'
    if verdict == 'pass':
        return 'SUGGESTION' if suggestions else 'PASS'
    if verdict == 'revise':
        return 'REVISE'
    if verdict in ('missing_evidence', 'clarify'):
        return 'INSUFFICIENT_EVIDENCE'
    return None
