"""One semantic contract for CLI, desktop and WeChat main conversation.

The transport adapters may handle authentication, attachments, explicit commands
and idempotency. They must not classify ordinary natural language. The model
returns a reply and an intent in one call; this module validates the result and
chooses a side-effect-free route before any policy/execution code runs.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping
from typing import Literal
import re

from .semantic_intent import SemanticIntent

Route = Literal['reply', 'clarify', 'handoff', 'work_control', 'work_inspect', 'proactive_continue', 'main_conversation']



_EXECUTION_CLAIM = re.compile(
    r"(?:我(?:会|将|要)|已经|已(?:经)?开始|正在|马上|接下来(?:我)?会|已完成|完成了)"
    r"[^。！？\n]{0,80}(?:读取|查看|检查|分析|执行|处理|转交|交接|创建|修改|写入|发送|搜索|查找)",
    re.I,
)

def has_unbacked_execution_claim(text: str) -> bool:
    """Detect a model claiming an action without proving that the executor ran it.

    This is only a safety net. The authoritative check is the structured route and
    the execution status supplied by the program-owned executor.
    """
    return bool(_EXECUTION_CLAIM.search(text or ''))

def validate_execution_consistency(decision: ConversationDecision | None,
                                   mode: ExecutionModeDecision | None, *,
                                   execution_status: str = 'not_required',
                                   handoff_created: bool = False) -> tuple[bool, str]:
    """Ensure the declared route and the recorded side effect agree."""
    if decision is None or mode is None:
        return True, ''
    if mode.resolved_mode == 'direct_conversation':
        return (execution_status == 'not_required', '普通对话不应带执行状态')
    if mode.resolved_mode == 'immediate_operation':
        return (execution_status in {'completed', 'failed', 'blocked'},
                '即时操作必须先有明确的执行结果')
    if mode.resolved_mode == 'persistent_work':
        return (handoff_created or execution_status in {'failed', 'blocked'},
                '持久工作必须有交接记录或明确失败状态')
    return False, '无法确认执行模式'

@dataclass(frozen=True)
class ConversationDecision:
    reply: str
    intent: SemanticIntent | None
    route: Route
    reason: str = ''

    @property
    def can_side_effect(self) -> bool:
        return self.route in {'handoff', 'work_control'} and self.intent is not None


@dataclass(frozen=True)
class ExecutionModeDecision:
    """Program-owned execution mode; the model can only request a mode."""

    requested_mode: str
    resolved_mode: str
    reason: str
    evidence: tuple[str, ...] = ()
    requires_runtime: bool = False
    requires_confirmation: bool = False

    def dump(self) -> dict[str, Any]:
        return {
            'requested_mode': self.requested_mode,
            'resolved_mode': self.resolved_mode,
            'reason': self.reason,
            'evidence': list(self.evidence),
            'requires_runtime': self.requires_runtime,
            'requires_confirmation': self.requires_confirmation,
        }


def resolve_execution_mode(intent: SemanticIntent | None, facts: Mapping[str, Any] | None = None) -> ExecutionModeDecision:
    """Resolve requested_mode from verifiable facts, never from model confidence alone."""
    facts = facts or {}
    requested = intent.requested_mode if intent is not None else 'unknown'
    evidence: list[str] = []
    if intent is None:
        return ExecutionModeDecision('unknown', 'clarify', '缺少可验证的意图提议', ('intent_missing',))
    if intent.domain == 'conversation' and intent.action in {'continue', 'new_topic'}:
        return ExecutionModeDecision(requested, 'direct_conversation', '普通对话不创建 Runtime', ('conversation',))
    if intent.confidence == 'low' or intent.uncertainties:
        return ExecutionModeDecision(requested, 'clarify', '意图不确定，不能授予执行模式', ('intent_uncertain',),
                                     requires_confirmation=bool(intent.needs_confirmation))
    persistent_keys = ('background', 'multi_step', 'checkpoint', 'resume', 'approval', 'schedule', 'delivery', 'tracking')
    persistent = [key for key in persistent_keys if facts.get(key)]
    # requested_mode is only a request from the model, never an authorization.
    # Once the validated intent is explicit and asks for a durable work item,
    # preserve that lifecycle even when no secondary fact has been populated yet.
    if (requested == 'persistent' and intent.domain == 'work'
            and intent.action not in {'inspect'}
            and intent.speech_act in {'request', 'query'}):
        persistent.append('requested_persistent')
    if persistent:
        evidence.extend(persistent)
        return ExecutionModeDecision(requested, 'persistent_work', '事实表明需要持久工作能力', tuple(evidence),
                                     requires_runtime=True, requires_confirmation=bool(intent.needs_confirmation))
    if intent.domain in {'work', 'media'} and intent.action not in {'inspect', 'summarize'}:
        evidence.append('operation')
        return ExecutionModeDecision(requested, 'immediate_operation', '一次性受控操作，不默认创建持久工作', tuple(evidence),
                                     requires_runtime=False, requires_confirmation=bool(intent.needs_confirmation))
    if intent.domain in {'work', 'media'}:
        return ExecutionModeDecision(requested, 'immediate_operation', '只读或即时操作', ('read_or_immediate',),
                                     requires_confirmation=bool(intent.needs_confirmation))
    return ExecutionModeDecision(requested, 'clarify', '无法从事实确定执行模式', ('facts_insufficient',),
                                 requires_confirmation=True)


def should_create_persistent_handoff(decision: ConversationDecision | None,
                                    mode: ExecutionModeDecision | None) -> bool:
    """Return whether this turn may create a durable work handoff.

    Intent routing is deliberately not enough.  The handoff boundary is a
    program-owned side effect and therefore requires both a work proposal and
    a resolved persistent lifecycle.  This keeps immediate operations and
    normal conversation out of the durable work queue.
    """
    return bool(
        decision is not None
        and decision.route == 'handoff'
        and mode is not None
        and mode.resolved_mode == 'persistent_work'
        and mode.requires_runtime
    )


def decide(reply: str, intent: SemanticIntent | None, *, proactive: bool = False) -> ConversationDecision:
    if intent is None:
        return ConversationDecision(reply, None, 'reply', '结构化意图不可用；保留普通回复，不授予副作用权限')
    if intent.domain == 'conversation':
        if proactive and intent.action == 'new_topic':
            return ConversationDecision(reply, intent, 'main_conversation', '主动话题已明确换题')
        return ConversationDecision(reply, intent, 'proactive_continue' if proactive else 'reply', '普通对话')
    if intent.domain == 'work' and intent.action in {'inspect', 'status', 'query'} and intent.confidence in {'high', 'medium'}:
        return ConversationDecision(reply, intent, 'work_inspect', '只读工作查询，不创建或恢复工作')
    if (
        intent.domain == 'work'
        and intent.confidence in {'high', 'medium'}
        and intent.action in {'create', 'update', 'continue', 'handoff', 'summarize'}
        and intent.speech_act not in {'discussion', 'how_to', 'unknown'}
    ):
        # A clear request should produce an editable handoff draft even when
        # scope or material details are missing.  The missing details remain
        # open questions; draft creation is not execution authorization.
        reason = '明确工作请求，进入受控交接草稿'
        if intent.needs_confirmation or intent.uncertainties:
            reason += '；待补充信息保留在草稿中，不直接执行'
        return ConversationDecision(reply, intent, 'handoff', reason)
    if intent.domain in {'channel', 'media'}:
        return ConversationDecision(reply, intent, 'work_control', '由程序状态和权限闸门处理')
    return ConversationDecision(reply, intent, 'clarify', '语义不确定，先澄清而不执行')
