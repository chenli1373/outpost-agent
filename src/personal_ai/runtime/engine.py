import asyncio
from dataclasses import dataclass
from itertools import count, islice

from ..capabilities.registry import ToolRegistry
from .context import ContextLimit, compact_messages, runtime_context_bytes
from ..domain.calls import ModelAdapter, ModelAuthenticationError, ModelDispatchBlocked, ModelProviderError, ModelTimeout
from ..domain.session import Message
from ..persistence.database import StateConflict
from ..persistence.repositories.runtime import GenerationReplaced, RuntimeStore, StaleModelResult
from .context.compactor import project_skill_repetitions
from .context.summary import SUMMARY_PREFIX, summary_request
from .hooks import RuntimeHooks, emit_compaction_hook, emit_observation, record_auto_compaction_block
from .turn import ModelTurnRunner, ReplyCommitError


@dataclass(frozen=True)
class RunResult:
    status: str
    text: str | None
    turns: int
    reason: str | None = None


class AgentLoop:
    """管理 Pi 回合的生命周期和上下文恢复；工具调用及后续推理由 Pi 原生循环完成。"""

    def __init__(self, adapter: ModelAdapter, runtime: RuntimeStore, *, registry=None, permission=None,
                 max_turns=None, max_context_chars=None, before_turn=None, before_dispatch=None, start_slot=None, turn_slot=None,
                 preserve_on_cancel=None, cancellation_outcome=None, user_cancelled=None, unfinished_text=None,
                 hooks=None, model_budget_factory=None, round_model_ceiling=None):
        self.runtime = runtime
        self.max_turns = max_turns
        self.round_model_ceiling = round_model_ceiling
        self.max_context_chars = max_context_chars
        self.model_budget_factory = model_budget_factory
        self.preserve_on_cancel = preserve_on_cancel
        self.cancellation_outcome = cancellation_outcome
        self.user_cancelled = user_cancelled
        self.before_turn = before_turn
        self.start_slot = start_slot
        self.hooks = hooks or RuntimeHooks()
        self.turn_runner = ModelTurnRunner(
            adapter, runtime, registry=registry or ToolRegistry(), turn_slot=turn_slot, hooks=self.hooks,
            unfinished_text=unfinished_text, permission=permission, before_dispatch=before_dispatch,
        )

    async def summarize_context(self, task_id, session_id, turn_number, through, fallback, detail, request):
        prompt, base, output_limit = request
        try:
            execution = await self.turn_runner.run(task_id, session_id, turn_number, prompt,
                                                   context_compacted=True, context_summary_through=through)
        except (ContextLimit, ModelProviderError, ModelDispatchBlocked) as error:
            reason = getattr(error, 'reason', 'context_limit')
            return fallback, detail | {'summary_status': 'failed', 'summary_reason': reason}, None
        turn = execution.turn
        text = (turn.text or '').strip()
        outcome = {'summary_model_call_id': execution.model_call_id}
        if turn.stop_reason != 'stop':
            reason = 'length' if turn.stop_reason == 'length' else 'incomplete_summary'
        elif not text:
            reason = 'empty_summary'
        elif len(text.encode()) > output_limit:
            reason = 'summary_byte_limit'
        else:
            reason = None
        if reason is not None:
            return fallback, detail | outcome | {'summary_status': 'unusable', 'summary_reason': reason}, None
        index = next((i for i, message in enumerate(base) if message.role == 'user'), 0)
        base.insert(index + 1, Message('assistant', SUMMARY_PREFIX + text))
        return base, detail | outcome | {
            'summary_status': 'completed',
            'chars_after': sum(len(message.content) for message in base),
            'bytes_after': sum(len(message.content.encode()) for message in base),
        }, text

    async def _compact_after_context_rejection(self, task_id, session_id, turn, through, original,
                                                context_limit, context_bytes, reason):
        failure_event = ('provider_context_compaction_failed' if reason == 'provider_context_limit'
                         else 'preflight_context_compaction_failed')
        if context_bytes is None and self.model_budget_factory is not None:
            try:
                budget = await self.model_budget_factory(self.runtime.task(task_id)['model_selection'])
            except StateConflict:
                self.runtime.event(task_id, session_id, failure_event,
                                   {'summary_status': 'failed', 'summary_reason': 'context_window_unavailable'})
                return reason
            context_bytes = runtime_context_bytes({'context_window': budget.context_window,
                                                   'max_output_tokens': budget.output_reserve})
        if context_bytes is None:
            return reason
        if context_limit is None:
            context_limit = context_bytes
        base = [message for message in original if message.role not in {'assistant', 'tool'}]
        request = summary_request(original, base, context_limit, context_bytes)
        if request is None:
            return reason
        decision = await emit_compaction_hook(
            self.hooks, self.runtime, task_id, session_id, 'before_compact',
            turn=turn, message_count=len(original), trigger='auto', custom_instructions=None,
        )
        if isinstance(decision, dict) and decision.get('decision') == 'block':
            record_auto_compaction_block(self.runtime, task_id, session_id, decision)
            return 'context_compaction_blocked'
        if isinstance(decision, str) and decision.strip():
            request = summary_request(original, base, context_limit, context_bytes, hook_instructions=decision)
            if request is None:
                return reason
        projected, detail, summary = await self.summarize_context(task_id, session_id, turn, through, original, {}, request)
        if detail['summary_status'] != 'completed':
            self.runtime.event(task_id, session_id, failure_event, detail)
            return reason
        detail = detail | {'chars_before': sum(len(message.content) for message in original),
                           'tool_results_compacted': sum(message.role == 'tool' for message in original)}
        self.runtime.save_context_view(task_id, session_id, through, projected, detail, manual=False)
        await emit_compaction_hook(self.hooks, self.runtime, task_id, session_id, 'after_compact',
                                   turn=turn, detail=detail.copy(), trigger='auto', compact_summary=summary)
        return None

    async def run(self, task_id, session_id, prompt=None, *, append_prompt=True):
        if append_prompt and prompt is None:
            raise ValueError('prompt is required for a new runtime run')
        if self.start_slot is None:
            if append_prompt:
                self.runtime.append_message(session_id, Message('user', prompt))
                self.runtime.event(task_id, session_id, 'user_message', {'chars': len(prompt)})
        else:
            async with self.start_slot():
                if append_prompt:
                    self.runtime.append_message(session_id, Message('user', prompt))
                    self.runtime.event(task_id, session_id, 'user_message', {'chars': len(prompt)})
        turn_number = 0
        try:
            task = self.runtime.task(task_id)
            context_limit = task['context_chars_limit']
            if context_limit is None:
                context_limit = self.max_context_chars
            context_bytes = runtime_context_bytes(task['model_selection'])
            explicit_context_limit = context_limit is not None
            if context_limit is None:
                context_limit = context_bytes
            used, last_turn = self.runtime.model_call_progress(session_id)
            limit = task['model_call_limit']
            limit = self.max_turns if limit is None else limit
            if self.round_model_ceiling is not None:
                limit = min(limit, self.round_model_ceiling) if limit is not None else self.round_model_ceiling
            remaining = None if limit is None else max(0, limit - used)
            reset_after_summary = False
            context_recovery_reason = None
            for turn_number in islice(count(last_turn + 1), remaining):
                # 轮内独立审批也占用任务模型额度。
                if (limit is not None and turn_number > last_turn + 1
                        and self.runtime.model_call_progress(session_id)[0] >= limit):
                    self.runtime.finish(task_id, session_id, 'iteration_limit', reason='max_turns')
                    return RunResult('iteration_limit', None, turn_number - 1, 'max_turns')
                if self.before_turn is not None:
                    await self.before_turn()
                messages, through = self.runtime.model_messages(session_id)
                original = messages
                if context_recovery_reason is not None:
                    reason = await self._compact_after_context_rejection(
                        task_id, session_id, turn_number, through, original, context_limit, context_bytes,
                        context_recovery_reason,
                    )
                    context_recovery_reason = None
                    if reason is not None:
                        self.runtime.finish(task_id, session_id, 'context_limit', reason=reason)
                        used_turn = self.runtime.model_call_progress(session_id)[1]
                        return RunResult('context_limit', None, used_turn, reason)
                    reset_after_summary = True
                    continue
                compacted = None
                if context_limit is not None:
                    try:
                        messages, compacted = compact_messages(
                            messages, context_limit, max_bytes=context_bytes, deduplicate_skills=True,
                        )
                        assistant_texts = [message.content for message in messages if message.role == 'assistant']
                        fragments = self.runtime.output_continuation_fragments(session_id)
                        for fragment in fragments:
                            if fragment not in assistant_texts:
                                raise ContextLimit('续写上下文不能丢弃已保存正文')
                            assistant_texts.remove(fragment)
                    except ContextLimit:
                        self.runtime.finish(task_id, session_id, 'context_limit', reason='context_limit',
                                            context_preflight={'chars_limit': context_limit, 'bytes_limit': context_bytes})
                        return RunResult('context_limit', None, turn_number - 1, 'context_limit')
                    if compacted is not None:
                        decision = await emit_compaction_hook(
                            self.hooks, self.runtime, task_id, session_id, 'before_compact',
                            turn=turn_number, message_count=len(original), trigger='auto', custom_instructions=None,
                        )
                        if isinstance(decision, dict) and decision.get('decision') == 'block':
                            reason = 'context_compaction_blocked'
                            record_auto_compaction_block(self.runtime, task_id, session_id, decision)
                            self.runtime.finish(task_id, session_id, 'context_limit', reason=reason)
                            return RunResult('context_limit', None, turn_number - 1, reason)
                        summarized_this_turn = False
                        compact_summary = None
                        if (context_bytes is not None and compacted.get('removed') and not fragments
                                and not reset_after_summary and (remaining is None or turn_number < last_turn + remaining)
                                and not self.runtime.has_context_summary_attempt_for_user_turn(task_id, session_id)):
                            request = summary_request(original, messages, context_limit, context_bytes,
                                                      hook_instructions=decision)
                            if request is not None:
                                messages, compacted, compact_summary = await self.summarize_context(
                                    task_id, session_id, turn_number, through, messages, compacted, request)
                                summarized_this_turn = reset_after_summary = True
                        self.runtime.save_context_view(task_id, session_id, through, messages, compacted, manual=False)
                        await emit_compaction_hook(
                            self.hooks, self.runtime, task_id, session_id, 'after_compact',
                            turn=turn_number, detail=compacted.copy(), trigger='auto', compact_summary=compact_summary,
                        )
                        if summarized_this_turn:
                            continue
                    self.runtime.record_context_usage(
                        task_id, sum(len(message.content) for message in messages), context_limit,
                        persist_limit=explicit_context_limit,
                    )
                else:
                    messages = project_skill_repetitions(messages)
                try:
                    execution = await self.turn_runner.run(
                        task_id, session_id, turn_number, messages,
                        context_compacted=compacted is not None or reset_after_summary, finalize_reply=True,
                    )
                except GenerationReplaced:
                    # 已消费的模型轮次仍计入预算；重新从 Runtime 构建输入。
                    reset_after_summary = False
                    continue
                except StaleModelResult:
                    raise
                except Exception as error:
                    if self.runtime.reconcile_interrupted_tools(task_id, session_id):
                        return RunResult('awaiting_user', None, turn_number, 'tool_result_missing')
                    if isinstance(error, ModelDispatchBlocked):
                        self.runtime.finish(task_id, session_id, 'blocked', reason=error.reason)
                        return RunResult('blocked', None, turn_number, error.reason)
                    if isinstance(error, ContextLimit) or (
                        isinstance(error, ModelProviderError) and error.reason == 'provider_context_limit'
                    ):
                        reason = 'context_limit' if isinstance(error, ContextLimit) else error.reason
                        if (error.can_compact_context
                                and (remaining is None or turn_number + 2 <= last_turn + remaining)
                                and original and original[-1].role == 'user'
                                and not self.runtime.output_continuation_fragments(session_id)
                                and not self.runtime.has_context_summary_attempt_for_user_turn(task_id, session_id)):
                            context_recovery_reason = reason
                            continue
                        self.runtime.finish(task_id, session_id, 'context_limit', reason=reason)
                        return RunResult('context_limit', None, turn_number, reason)
                    if isinstance(error, (ModelAuthenticationError, ModelProviderError, ModelTimeout, ReplyCommitError)):
                        self.runtime.finish(task_id, session_id, 'failed', reason=error.reason)
                        return RunResult('failed', None, turn_number, error.reason)
                    raise
                reset_after_summary = False
                turn = execution.turn
                if turn.stop_reason == 'user_input_required':
                    return RunResult('blocked', turn.text, turn_number, turn.stop_reason)
                if execution.artifact is not None:
                    await emit_observation(
                        self.hooks, self.runtime, task_id, session_id, 'artifact_written',
                        artifact=execution.artifact,
                    )
                    return RunResult('completed', self.runtime.read_artifact(task_id, execution.artifact['id'])['content'], turn_number)
                if self.runtime.reconcile_interrupted_tools(task_id, session_id):
                    return RunResult('awaiting_user', None, turn_number, 'tool_result_missing')
                detail = self.runtime.turn_detail(execution.model_call_id, turn_number, turn.stop_reason, turn.tokens)
                if (turn.stop_reason == 'file_delivery_missing'
                        and (limit is None or self.runtime.model_call_progress(session_id)[0] < limit)
                        and self.runtime.can_repair_delivery(task_id, session_id, execution.model_call_id)):
                    self.runtime.event(task_id, session_id, 'model_turn', detail)
                    self.runtime.event(task_id, session_id, 'delivery_repair_requested',
                                       {'model_call_id': execution.model_call_id})
                    continue
                if turn.text and turn.stop_reason != 'length':
                    self.runtime.append_message(session_id, Message('assistant', turn.text))
                self.runtime.event(task_id, session_id, 'model_turn', detail)
                reason = 'output_limit' if turn.stop_reason == 'length' else turn.stop_reason
                status = {'output_limit': 'output_limit', 'context_limit': 'context_limit',
                          'context_compaction_blocked': 'context_limit',
                          'permission_revoked': 'blocked', 'permission_expired': 'blocked',
                          'project_trust_revoked': 'blocked', 'tool_proposal_limit': 'blocked',
                          'tool_policy_unavailable': 'blocked', 'tool_policy_timeout': 'blocked',
                          'tool_budget_exhausted': 'blocked', 'tool_batch_hook_blocked': 'blocked',
                          'command_not_authorized': 'blocked', 'tool_requests_denied': 'blocked',
                          'permission_not_authorized': 'blocked', 'unattended_permission_blocked': 'blocked',
                          'web_approval_not_granted': 'blocked', 'file_delivery_missing': 'blocked',
                          'overwrite_requires_explicit_authorization': 'blocked'}.get(reason, 'failed')
                self.runtime.finish(task_id, session_id, status, reason=reason)
                return RunResult(status, turn.text, turn_number, reason)
            self.runtime.finish(task_id, session_id, 'iteration_limit', reason='max_turns')
            return RunResult('iteration_limit', None, last_turn + remaining, 'max_turns')
        except asyncio.CancelledError:
            if (not (self.preserve_on_cancel and self.preserve_on_cancel())
                    and self.runtime.task(task_id)['status'] in {'running', 'paused'}
                    and not self.runtime.reconcile_interrupted_tools(
                        task_id, session_id, user_cancelled=bool(self.user_cancelled and self.user_cancelled()))):
                status, reason = self.cancellation_outcome() if self.cancellation_outcome else ('cancelled', 'cancelled')
                self.runtime.finish(task_id, session_id, status, reason=reason)
            raise
        except StaleModelResult:
            raise
        except Exception:
            if (self.runtime.task(task_id)['status'] in {'running', 'paused'}
                    and self.runtime.reconcile_interrupted_tools(task_id, session_id)):
                return RunResult('awaiting_user', None, turn_number, 'tool_result_missing')
            raise
