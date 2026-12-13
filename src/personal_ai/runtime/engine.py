import asyncio
import copy
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from itertools import count, islice

from ..capabilities.registry import ToolRegistry
from .context import ContextLimit, compact_messages, runtime_context_bytes
from ..domain.calls import ModelAdapter, ModelAuthenticationError, ModelDispatchBlocked, ModelProviderError, ModelTimeout, ToolGateway, ToolResult
from ..domain.session import Message
from ..persistence.database import StateConflict
from ..persistence.repositories.runtime import RuntimeStore
from .context.compactor import project_skill_repetitions
from .context.summary import SUMMARY_PREFIX, summary_request
from .hooks import RuntimeHooks, emit_compaction_hook, emit_observation, observe_tool_batch, record_auto_compaction_block
from .turn import ModelTurnRunner, ReplyCommitError


@dataclass(frozen=True)
class RunResult:
    status: str
    text: str | None
    turns: int
    reason: str | None = None


class AgentLoop:
    def __init__(self, adapter: ModelAdapter, runtime: RuntimeStore, *, registry=None, gateway: ToolGateway | None = None,
                 policy=None, permission=None,
                 max_turns=None, max_context_chars=None, before_turn=None, before_dispatch=None, start_slot=None, turn_slot=None,
                 preserve_on_cancel=None, cancellation_outcome=None, unfinished_text=None,
                 hooks=None, tool_hook_timeout=5.0, model_budget_factory=None, round_model_ceiling=None):
        self.adapter = adapter
        self.runtime = runtime
        self.registry = registry or ToolRegistry()
        self.gateway = gateway
        self.policy = policy
        self.permission = permission
        self.max_turns = max_turns
        self.round_model_ceiling = round_model_ceiling
        self.max_context_chars = max_context_chars
        self.model_budget_factory = model_budget_factory
        self.preserve_on_cancel = preserve_on_cancel
        self.cancellation_outcome = cancellation_outcome
        if type(tool_hook_timeout) not in (int, float) or tool_hook_timeout <= 0:
            raise ValueError('tool_hook_timeout must be positive')
        self.tool_hook_timeout = float(tool_hook_timeout)
        self.before_turn = before_turn
        self.start_slot = start_slot
        self.turn_slot = turn_slot
        self.hooks = hooks or RuntimeHooks()
        self.turn_runner = ModelTurnRunner(
            adapter, runtime, registry=self.registry, turn_slot=turn_slot, hooks=self.hooks,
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
        if turn.tool_calls:
            reason = 'summary_tool_calls'
        elif turn.stop_reason != 'stop':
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

    async def _observe_tool_batch(self, task_id, session_id, model_call_id, batch):
        if batch is None:
            return False, None, ()
        calls = self.runtime.resolved_tool_batch(session_id, model_call_id, list(batch))
        if calls is None:
            return False, None, ()
        return await observe_tool_batch(self.hooks, self.runtime, task_id, session_id,
                                        timeout=self.tool_hook_timeout, model_call_id=model_call_id,
                                        tool_calls=[call | batch[call['tool_call_id']] for call in calls])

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
            batch_view = {}
            batch_compacted = False
            batch_reminder = None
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
                if batch_view:
                    messages = [batch_view.get(message.tool_call_id, message) if message.role == 'tool' else message
                                for message in messages]
                fixed = frozenset(batch_view.values())
                if batch_reminder is not None:
                    fixed |= {batch_reminder}
                compacted = None
                if context_limit is not None:
                    try:
                        messages, compacted = compact_messages(
                            messages, context_limit, max_bytes=context_bytes, deduplicate_skills=True,
                            fixed_messages=fixed,
                        )
                        if batch_compacted:
                            changed = sum(message.role == 'tool' and message.tool_call_id in batch_view
                                          and batch_view[message.tool_call_id] != message for message in original)
                            if changed:
                                compacted = dict(compacted or {})
                                compacted['tool_results_compacted'] = compacted.get('tool_results_compacted', 0) + changed
                                compacted['tool_chars_before'] = sum(len(item.content) for item in original
                                                                    if item.role == 'tool')
                                compacted['tool_chars_after'] = sum(len(item.content) for item in messages
                                                                   if item.role == 'tool')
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
                                                      hook_instructions=decision, fixed_messages=fixed)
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
                            batch_compacted = False
                            continue
                    self.runtime.record_context_usage(
                        task_id, sum(len(message.content) for message in messages), context_limit,
                        persist_limit=explicit_context_limit,
                    )
                else:
                    messages = project_skill_repetitions(messages, fixed)
                batch_view = {}
                batch_compacted = False
                batch_reminder = None
                try:
                    execution = await self.turn_runner.run(
                        task_id, session_id, turn_number, messages,
                        context_compacted=compacted is not None or reset_after_summary, finalize_reply=True,
                    )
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
                                and not fixed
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
                model_call_id, turn = execution.model_call_id, execution.turn
                if execution.artifact is not None:
                    await emit_observation(
                        self.hooks, self.runtime, task_id, session_id, 'artifact_written',
                        artifact=execution.artifact,
                    )
                    return RunResult('completed', self.runtime.read_artifact(task_id, execution.artifact['id'])['content'], turn_number)
                if self.runtime.reconcile_interrupted_tools(task_id, session_id):
                    return RunResult('awaiting_user', None, turn_number, 'tool_result_missing')
                detail = {
                    'turn': turn_number, 'tool_calls': len(turn.tool_calls),
                    'stop_reason': turn.stop_reason, 'tokens': turn.tokens,
                }
                if turn.text and turn.stop_reason != 'length':
                    self.runtime.append_message(session_id, Message('assistant', turn.text))
                self.runtime.event(task_id, session_id, 'model_turn', detail)
                if not turn.tool_calls:
                    reason = 'output_limit' if turn.stop_reason == 'length' else turn.stop_reason
                    status = {'output_limit': 'output_limit', 'context_limit': 'context_limit',
                              'context_compaction_blocked': 'context_limit',
                              'tool_proposal_limit': 'blocked',
                              'tool_policy_unavailable': 'blocked', 'tool_policy_timeout': 'blocked',
                              'tool_budget_exhausted': 'blocked', 'tool_batch_hook_blocked': 'blocked',
                              'permission_not_authorized': 'blocked', 'unattended_permission_blocked': 'blocked',
                              'web_approval_not_granted': 'blocked',
                              'overwrite_requires_explicit_authorization': 'blocked'}.get(reason, 'failed')
                    self.runtime.finish(task_id, session_id, status, reason=reason)
                    return RunResult(status, turn.text, turn_number, reason)
                batch = ({call.id: {'tool_input': copy.deepcopy(call.arguments), 'tool_response': None}
                          for call in turn.tool_calls} if 'after_tool_batch' in self.hooks.handlers else None)
                if self.gateway is None:
                    for call in turn.tool_calls:
                        record_id = self.runtime.record_tool_call(
                            task_id, session_id, call, model_call_id=model_call_id)
                        self.runtime.finish_tool_call(record_id, status='denied',
                                                      reason='tool_gateway_missing')
                    await self._observe_tool_batch(task_id, session_id, model_call_id, batch)
                    self.runtime.finish(task_id, session_id, 'blocked', reason='tool_gateway_missing')
                    return RunResult('blocked', turn.text, turn_number, 'tool_gateway_missing')
                tool_stop = None
                for call in turn.tool_calls:
                    if not self.runtime.reserve_tool_proposal(task_id):
                        reason = 'tool_proposal_limit'
                        self.runtime.record_tool_call(task_id, session_id, call, model_call_id=model_call_id,
                                                      status='denied', reason=reason, side_effect='none')
                        self.runtime.event(task_id, session_id, 'tool_denied', {
                            'tool': call.name, 'call_id': call.id, 'reason': reason,
                        })
                        tool_stop = ('blocked', reason)
                        break
                    tool_record_id = self.runtime.record_tool_call(
                        task_id, session_id, call, model_call_id=model_call_id)
                    denial_reason = None
                    denied_preview = None
                    dispatched = False
                    try:
                        binding = self.registry.get(call.name)
                    except KeyError:
                        denial_reason = f'Unknown capability: {call.name}'
                        result = ToolResult('denied', denial_reason)
                    else:
                        schema_error = self.registry.validate(call, binding)
                        if schema_error is None and self.runtime.repeats_unknown_tool(tool_record_id):
                            schema_error = 'tool_replay_blocked'
                        if schema_error:
                            self.runtime.event(task_id, session_id, 'tool_denied', {
                                'tool': call.name, 'call_id': call.id, 'reason': schema_error,
                            })
                            denial_reason = schema_error
                            result = ToolResult('denied', schema_error)
                        else:
                            # A hook may suspend execution; check the live grant after it returns.
                            try:
                                loop = asyncio.get_running_loop()
                                deadline = loop.time() + self.tool_hook_timeout
                                hook_decision = await asyncio.wait_for(self.hooks.emit(
                                    'before_tool_call', task_id=task_id, session_id=session_id,
                                    model_call_id=model_call_id, tool_call_id=call.id,
                                    tool=call.name, capability=binding.capability,
                                    tool_input=copy.deepcopy(call.arguments),
                                ), timeout=self.tool_hook_timeout)
                                if loop.time() >= deadline:
                                    denial_reason = 'tool_policy_timeout'
                                elif hook_decision == 'deny':
                                    denial_reason = 'tool_hook_denied'
                            except asyncio.TimeoutError:
                                denial_reason = 'tool_policy_timeout'
                            except (Exception, asyncio.CancelledError) as error:
                                if isinstance(error, asyncio.CancelledError) and asyncio.current_task().cancelling():
                                    raise
                                denial_reason = 'tool_hook_failed'
                                self.runtime.event(task_id, session_id, 'runtime_hook_failed', {
                                    'hook': 'before_tool_call', 'error': type(error).__name__,
                                })
                            if denial_reason is not None:
                                content = json.dumps({'status': 'denied', 'summary': denial_reason},
                                                     ensure_ascii=False)
                                self.runtime.finish_tool_call(
                                    tool_record_id, status='denied', reason=denial_reason,
                                    side_effect='none', content=content)
                                if batch is not None:
                                    batch[call.id]['tool_response'] = content
                                self.runtime.event(task_id, session_id, 'tool_denied', {
                                    'tool': call.name, 'call_id': call.id, 'reason': denial_reason,
                                })
                                tool_stop = ('blocked', denial_reason)
                                break
                            permission = self.permission.review(call, binding) if self.permission else None
                            if permission is not None and not permission.allowed:
                                self.runtime.event(task_id, session_id, 'tool_denied', {
                                    'tool': call.name, 'call_id': call.id, 'reason': permission.reason,
                                })
                                denial_reason = permission.reason
                                result = ToolResult('denied', permission.reason)
                            else:
                                self.runtime.event(task_id, session_id, 'tool_reviewed', {
                                    'tool': call.name, 'call_id': call.id, 'status': 'delegated_to_policy',
                                })
                                decision = self.policy.review(call, binding) if self.policy else None
                                if decision is not None and not decision.allowed:
                                    self.runtime.event(task_id, session_id, 'tool_denied', {
                                        'tool': call.name, 'call_id': call.id, 'reason': decision.reason,
                                    })
                                    denial_reason = decision.reason
                                    denied_preview = decision.edit_preview
                                    result = ToolResult('denied', decision.reason)
                                else:
                                    if self.runtime.dispatch_tool_call(
                                        tool_record_id, side_effect=binding.side_effect,
                                        edit_preview=decision.edit_preview if decision is not None else None,
                                        edit_snapshot=decision.edit_snapshot if decision is not None else None,
                                    ):
                                        dispatched = True
                                        result = await self.gateway.execute(call, binding)
                                    else:
                                        denial_reason = 'tool_budget_exhausted'
                                        self.runtime.event(task_id, session_id, 'tool_denied', {
                                            'tool': call.name, 'call_id': call.id, 'reason': denial_reason,
                                        })
                                        result = ToolResult('denied', denial_reason)
                    content = json.dumps({'status': result.status, 'summary': result.summary,
                                          'data': result.data, 'raw_ref': result.raw_ref,
                                          'side_effect': result.side_effect,
                                          'retryable': result.retryable}, ensure_ascii=False)
                    self.runtime.finish_tool_call(
                        tool_record_id, status=result.status,
                        reason=denial_reason or (result.status if result.status != 'ok' else None),
                        side_effect=result.side_effect, edit_preview=denied_preview,
                        content=content,
                    )
                    if batch is not None:
                        batch[call.id]['tool_response'] = content
                    if dispatched:
                        await asyncio.gather(*(
                            emit_observation(
                                self.hooks, self.runtime, task_id, session_id, observer,
                                timeout=self.tool_hook_timeout, handler=handler,
                                model_call_id=model_call_id, tool_call_id=call.id,
                                tool=call.name, status=result.status, side_effect=result.side_effect,
                                tool_input=copy.deepcopy(call.arguments),
                                tool_result={'status': result.status, 'summary': result.summary,
                                             'data': copy.deepcopy(result.data), 'raw_ref': result.raw_ref,
                                             'retryable': result.retryable},
                            ) for observer, handler in self.hooks.tool_observers(result.status)
                        ))
                    if result.status == 'denied' and self.permission is not None and self.permission.unattended:
                        self.permission.denied_operations[(call.name, denial_reason or result.summary)] = None
                        continue
                    if result.status != 'ok':
                        status = 'awaiting_user' if result.status == 'unknown' else 'blocked'
                        if result.status == 'unknown':
                            self.runtime.event(task_id, session_id, 'awaiting_user', {
                                'tool': call.name, 'call_id': call.id,
                                'reason': 'tool_result_unknown',
                            })
                        reason = ('permission_not_authorized' if call.name == 'web_fetch'
                                  and denial_reason == 'permission_not_authorized' else result.status)
                        tool_stop = (status, reason)
                        break
                if batch is not None and tool_stop is None and (remaining is None or turn_number < last_turn + remaining):
                    source, _ = self.runtime.model_messages(session_id)
                    if context_limit is None:
                        projected = project_skill_repetitions(source)
                    else:
                        try:
                            projected, projection = compact_messages(
                                source, context_limit, max_bytes=context_bytes, deduplicate_skills=True,
                                batch_calls=batch,
                            )
                            batch_compacted = projection is not None
                        except ContextLimit:
                            # The batch still observes resolved results when no request can fit.
                            projected = source
                    batch_view = {message.tool_call_id: message for message in projected
                                  if message.role == 'tool' and message.tool_call_id in batch}
                    for call_id, message in batch_view.items():
                        batch[call_id]['tool_response'] = message.content
                batch_blocked, batch_context, files = await self._observe_tool_batch(
                    task_id, session_id, model_call_id, batch)
                if tool_stop is None and batch_blocked:
                    tool_stop = ('blocked', 'tool_batch_hook_blocked')
                    if batch_context is not None:
                        self.runtime.append_message(session_id, Message('hook_context', batch_context, tool_stop[1]))
                if tool_stop is not None:
                    status, reason = tool_stop
                    self.runtime.finish(task_id, session_id, status, reason=reason)
                    return RunResult(status, turn.text, turn_number, reason)
                if batch_context is not None:
                    self.runtime.append_hook_context(session_id, batch_context, files)
                    batch_reminder = Message('hook_context', batch_context)
            self.runtime.finish(task_id, session_id, 'iteration_limit', reason='max_turns')
            return RunResult('iteration_limit', None, last_turn + remaining, 'max_turns')
        except asyncio.CancelledError:
            if (not (self.preserve_on_cancel and self.preserve_on_cancel())
                    and self.runtime.task(task_id)['status'] in {'running', 'paused'}
                    and not self.runtime.reconcile_interrupted_tools(task_id, session_id)):
                status, reason = self.cancellation_outcome() if self.cancellation_outcome else ('cancelled', 'cancelled')
                self.runtime.finish(task_id, session_id, status, reason=reason)
            raise
        except Exception:
            if (self.runtime.task(task_id)['status'] in {'running', 'paused'}
                    and self.runtime.reconcile_interrupted_tools(task_id, session_id)):
                return RunResult('awaiting_user', None, turn_number, 'tool_result_missing')
            raise
