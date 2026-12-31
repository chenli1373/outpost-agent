"""One model turn and its persistence boundary."""

import asyncio
from contextlib import nullcontext
from dataclasses import dataclass, replace
from sqlite3 import Error as SQLiteError

from ..domain.questions import model_question
from ..domain.calls import ModelAdapter, ModelDispatchBlocked, ModelProviderError, ModelTurn
from ..persistence.repositories.runtime import RuntimeStore, StaleModelResult
from .context import ContextLimit
from .hooks import RuntimeHooks, emit_observation


MODEL_OBSERVER_TIMEOUT = 5.0


class ReplyCommitError(RuntimeError):
    reason = 'reply_commit_failed'


@dataclass(frozen=True)
class TurnExecution:
    model_call_id: int
    turn: ModelTurn
    artifact: dict | None


class ModelTurnRunner:
    def __init__(self, adapter: ModelAdapter, runtime: RuntimeStore, *, registry,
                 turn_slot=None, hooks=None, unfinished_text=None, permission=None, before_dispatch=None):
        self.adapter = adapter
        self.runtime = runtime
        self.registry = registry
        self.turn_slot = turn_slot
        self.hooks = hooks or RuntimeHooks()
        self.unfinished_text = unfinished_text
        self.permission = permission
        self.before_dispatch = before_dispatch

    async def _observe(self, name, task_id, session_id, *, turn, model_call_id, stop_reason, tokens):
        await asyncio.gather(*(
            emit_observation(
                self.hooks, self.runtime, task_id, session_id, name,
                handler=handler, timeout=MODEL_OBSERVER_TIMEOUT, turn=turn,
                model_call_id=model_call_id, stop_reason=stop_reason, tokens=tokens,
            ) for handler in self.hooks.observers(name)
        ))

    async def run(self, task_id, session_id, turn_number, messages, *, context_compacted=False, finalize_reply=False, context_summary_through=None):
        if self.before_dispatch is not None:
            await self.before_dispatch()
        model_call_id = self.runtime.start_model_call(
            task_id, session_id, turn_number, context_summary_through=context_summary_through,
        )
        turn = None
        try:
            bind_model_call = getattr(self.adapter, 'bind_model_call', None)
            if bind_model_call is not None:
                bind_model_call(model_call_id)
            await self.hooks.emit('before_model_call', task_id=task_id, session_id=session_id,
                                  turn=turn_number, model_call_id=model_call_id)
            async with self.turn_slot() if self.turn_slot else nullcontext():
                reset_context = getattr(self.adapter, 'reset_context', None)
                if context_compacted and reset_context is not None:
                    await reset_context()
                if asyncio.current_task().cancelling():
                    raise asyncio.CancelledError
                if context_summary_through is None:
                    self.runtime.apply_model_input(task_id, session_id, model_call_id)
                    turn = await self.adapter.send(messages, self.registry.list())
                else:
                    summarize = getattr(self.adapter, 'send_context_summary', None)
                    turn = await (summarize(messages) if summarize else self.adapter.send(messages, ()))
            # 适配器可能在清理连接时消化取消并返回迟到结果；提交前以执行任务为准。
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError
        except StaleModelResult:
            raise
        except asyncio.CancelledError:
            text = self.unfinished_text(model_call_id, cancelled=True) if finalize_reply and self.unfinished_text else None
            usage = (dict(tokens=turn.tokens, tokens_partial=turn.tokens_partial, token_usage=turn.token_usage)
                     if turn is not None else {})
            self.runtime.finish_model_call(model_call_id, status='cancelled', stop_reason='cancelled',
                                           interrupted_text=text, **usage)
            raise
        except ContextLimit:
            self.runtime.finish_model_call(model_call_id, status='blocked', stop_reason='context_limit')
            raise
        except ModelDispatchBlocked as error:
            self.runtime.finish_model_call(model_call_id, status='blocked', stop_reason=error.reason)
            raise
        except ModelProviderError as error:
            provider_failure = error.reason.startswith('provider_') or error.reason == 'model_timeout'
            text = self.unfinished_text(model_call_id) if finalize_reply and provider_failure and self.unfinished_text else None
            self.runtime.finish_model_call(model_call_id, status='failed', stop_reason=error.reason,
                                           tokens=error.tokens, tokens_partial=error.tokens_partial,
                                           token_usage=error.token_usage, interrupted_text=text)
            if context_summary_through is None and provider_failure:
                await self._observe('after_model_failure', task_id, session_id, turn=turn_number,
                                    model_call_id=model_call_id, stop_reason=error.reason, tokens=error.tokens)
            raise
        except Exception as error:
            self.runtime.finish_model_call(model_call_id, status='failed', stop_reason=type(error).__name__)
            raise
        final_text = None
        if (finalize_reply and turn.stop_reason == 'stop'
                and self.permission is not None and self.permission.denied_operations):
            denials = '；'.join(f'{tool}（{reason}）' for tool, reason in self.permission.denied_operations)
            text = (turn.text or '').strip()
            notice = f'无人值守权限记录：以下操作被拦截，需核对并补充相应授权。{denials}'
            if not text or text.startswith('任务受阻'):
                turn = replace(turn, stop_reason='unattended_permission_blocked',
                               text=f'{text or "任务受阻"}\n\n{notice}')
            else:
                turn = replace(turn, text=f'{notice}\n\n{text}')
        if finalize_reply and turn.stop_reason == 'stop' and turn.text:
            if not self.runtime.reconcile_interrupted_tools(task_id, session_id):
                if (model_question(turn.text, marked_only=True)
                        and self.runtime.inputs.has_work_receipt(task_id, session_id)):
                    turn = replace(turn, stop_reason='user_input_required')
                elif (delivery := self.runtime.delivery_check(task_id, session_id)).missing:
                    turn = replace(turn, stop_reason='file_delivery_missing',
                                   text=delivery.explanation())
                elif denial := self.runtime.rejected_work_reason(task_id, session_id, model_call_id):
                    turn = replace(turn, stop_reason=denial)
                else:
                    final_text = turn.text
        usage = {'tokens': turn.tokens, 'tokens_partial': turn.tokens_partial, 'token_usage': turn.token_usage}
        try:
            artifact = self.runtime.finish_model_call(
                model_call_id, status='completed', stop_reason=turn.stop_reason, final_text=final_text,
                question_text=turn.text if turn.stop_reason == 'user_input_required' else None,
                partial_text=turn.text if turn.stop_reason == 'length' and context_summary_through is None else None, **usage,
            )
        except SQLiteError as error:
            if final_text is None:
                raise
            self.runtime.finish_model_call(model_call_id, status='failed', stop_reason=ReplyCommitError.reason, **usage)
            raise ReplyCommitError('无法保存最终回复') from error
        observer = ('after_model_failure' if turn.stop_reason == 'length' and context_summary_through is None
                    else 'after_model_call')
        await self._observe(observer, task_id, session_id, turn=turn_number,
                            model_call_id=model_call_id, stop_reason=turn.stop_reason, tokens=turn.tokens)
        return TurnExecution(model_call_id, turn, artifact)


__all__ = ['ModelTurnRunner', 'ReplyCommitError', 'TurnExecution']
