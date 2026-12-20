"""Execution gate for structured conversation intents.

Intent understanding never grants authority. This module turns a validated
model result into a conservative next step for callers: execute, confirm, or
clarify. It has no side effects and is shared by CLI, desktop and connectors.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from .semantic_intent import SemanticIntent


HIGH_RISK_ACTIONS = frozenset({
    'unbind', 'delete', 'send', 'upload', 'export', 'approve', 'retry',
    'resume', 'cancel', 'pause', 'change_permission', 'schedule',
})
READ_ONLY_ACTIONS = frozenset({
    'inspect', 'connection_status', 'list', 'show', 'summarize', 'help',
})


@dataclass(frozen=True)
class IntentPolicyDecision:
    outcome: str  # execute | confirm | clarify | reject
    reason: str
    action: str

    @property
    def executable(self):
        return self.outcome == 'execute'


def evaluate(intent: SemanticIntent, *, allowed_actions: Iterable[str] = (),
             state_available: bool = True) -> IntentPolicyDecision:
    allowed = set(allowed_actions)
    if intent.domain == 'unknown' or intent.action in {'unknown', 'ambiguous', 'route'}:
        return IntentPolicyDecision('clarify', '无法可靠确定用户想做什么', intent.action)
    if allowed and intent.action not in allowed:
        return IntentPolicyDecision('reject', '该入口不允许这个动作', intent.action)
    if not state_available:
        return IntentPolicyDecision('clarify', '缺少执行所需的当前状态或目标', intent.action)
    if intent.uncertainties or intent.confidence != 'high':
        return IntentPolicyDecision('clarify', '模型对目标或动作仍不确定', intent.action)
    if intent.action in HIGH_RISK_ACTIONS or intent.needs_confirmation:
        return IntentPolicyDecision('confirm', '该动作可能产生不可逆或外发副作用', intent.action)
    if intent.action in READ_ONLY_ACTIONS:
        return IntentPolicyDecision('execute', '低风险且目标明确', intent.action)
    # High confidence is not authority. Unknown or mutating actions remain
    # behind an explicit confirmation/policy path even when the model sounds
    # certain.
    return IntentPolicyDecision('clarify', '动作可能产生副作用，需经过专门策略或确认', intent.action)
