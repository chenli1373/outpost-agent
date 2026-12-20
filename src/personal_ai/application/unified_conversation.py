"""One semantic contract for CLI, desktop and WeChat main conversation.

The transport adapters may handle authentication, attachments, explicit commands
and idempotency. They must not classify ordinary natural language. The model
returns a reply and an intent in one call; this module validates the result and
chooses a side-effect-free route before any policy/execution code runs.
"""
from dataclasses import dataclass
from typing import Literal

from .semantic_intent import SemanticIntent

Route = Literal['reply', 'clarify', 'handoff', 'work_control', 'proactive_continue', 'main_conversation']

@dataclass(frozen=True)
class ConversationDecision:
    reply: str
    intent: SemanticIntent | None
    route: Route
    reason: str = ''

    @property
    def can_side_effect(self) -> bool:
        return self.route in {'handoff', 'work_control'} and self.intent is not None


def decide(reply: str, intent: SemanticIntent | None, *, proactive: bool = False) -> ConversationDecision:
    if intent is None:
        return ConversationDecision(reply, None, 'reply', '结构化意图不可用；保留普通回复，不授予副作用权限')
    if intent.domain == 'conversation':
        if proactive and intent.action == 'new_topic':
            return ConversationDecision(reply, intent, 'main_conversation', '主动话题已明确换题')
        return ConversationDecision(reply, intent, 'proactive_continue' if proactive else 'reply', '普通对话')
    if intent.domain == 'work' and intent.speech_act == 'request' and intent.confidence == 'high':
        if intent.needs_confirmation or intent.uncertainties:
            return ConversationDecision(reply, intent, 'clarify', '工作请求仍需要确认或补充信息')
        return ConversationDecision(reply, intent, 'handoff', '明确工作请求，进入受控交接')
    if intent.domain in {'channel', 'media'}:
        return ConversationDecision(reply, intent, 'work_control', '由程序状态和权限闸门处理')
    return ConversationDecision(reply, intent, 'clarify', '语义不确定，先澄清而不执行')
