"""Deterministic runtime lifecycle hooks.

Hooks observe runtime boundaries; they do not grant permissions or replace the
persisted event stream.
"""

import asyncio
from copy import deepcopy
from hashlib import sha256
import inspect


COMPACTION_HOOK_TIMEOUT = 5.0
COMPACTION_INSTRUCTION_CHARS = 10_000
HOOK_REASON_BYTES = 4096
TOOL_BATCH_CONTEXT_CHARS = 10_000
TOOL_BATCH_CONTEXT_PREVIEW_CHARS = 2_000


def _escape_reminder_tags(text):
    return text.replace('<system-reminder>', '&lt;system-reminder>').replace(
        '</system-reminder>', '&lt;/system-reminder>')


def hook_block_reason(value):
    if not isinstance(value, str):
        return ''
    printable = ''.join(char for char in value[:HOOK_REASON_BYTES] if char.isprintable() or char.isspace())
    reason = ' '.join(printable.split()).encode()[:HOOK_REASON_BYTES].decode(errors='ignore')
    return _escape_reminder_tags(reason)


def record_auto_compaction_block(runtime, task_id, session_id, decision):
    detail = {'trigger': 'auto'}
    if message := hook_block_reason(decision.get('reason')):
        detail['hook_reason'] = message
    runtime.event(task_id, session_id, 'context_compaction_blocked', detail)


class RuntimeHooks:
    def __init__(self, handlers=None):
        self.handlers = dict(handlers or {})

    async def emit(self, name, **payload):
        handler = self.handlers.get(name)
        if handler is None:
            return
        return await self._invoke(handler, payload)

    @staticmethod
    async def _invoke(handler, payload):
        result = handler(payload)
        if inspect.isawaitable(result):
            result = await result
        return result

    def tool_observers(self, status):
        if status not in {'ok', 'failed', 'partial', 'timeout'}:
            return
        names = ('after_tool_call',) if status == 'ok' else ('after_tool_call', 'after_tool_failure')
        for name in names:
            for handler in self.observers(name):
                yield name, handler

    def observers(self, name):
        handlers = self.handlers.get(name, ())
        return handlers if isinstance(handlers, (list, tuple)) else (handlers,)


async def emit_observation(hooks, runtime, task_id, session_id, name, *, timeout=None, handler=None, **payload):
    """Run a post-result hook without changing the persisted runtime outcome."""
    try:
        return await _emit_best_effort(hooks, runtime, task_id, session_id, name, timeout=timeout,
                                       handler=handler, **payload)
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            raise
        runtime.event(task_id, session_id, 'runtime_hook_failed', {
            'hook': name,
            'error': 'CancelledError',
        })


async def observe_tool_batch(hooks, runtime, task_id, session_id, *, timeout, model_call_id, tool_calls):
    tool_calls = [
        {'tool_name': call['tool'], 'tool_use_id': call['tool_call_id']} | call
        for call in tool_calls
    ]
    handlers = hooks.handlers.get('after_tool_batch')
    if isinstance(handlers, (list, tuple)):
        results = await asyncio.gather(*(
            emit_observation(hooks, runtime, task_id, session_id, 'after_tool_batch', timeout=timeout,
                             handler=handler, model_call_id=model_call_id, tool_calls=deepcopy(tool_calls))
            for handler in handlers
        ))
    else:
        results = [await emit_observation(hooks, runtime, task_id, session_id, 'after_tool_batch',
                                          timeout=timeout, model_call_id=model_call_id, tool_calls=tool_calls)]
    decisions = [result for result in results if isinstance(result, dict)]
    for decision in decisions:
        if decision.get('decision') != 'block' and decision.get('continue') is not False:
            continue
        fields = ('reason', 'stopReason') if decision.get('decision') == 'block' else ('stopReason', 'reason')
        for field in fields:
            if reason := hook_block_reason(decision.get(field)):
                return True, reason, ()
        return True, None, ()

    contexts = []
    files = []
    for decision in decisions:
        context, attachment = _batch_additional_context(runtime, task_id, session_id, decision)
        if context:
            contexts.append(context)
        if attachment is not None:
            files.append(attachment)
    return False, '\n\n'.join(contexts) or None, files


def _batch_additional_context(runtime, task_id, session_id, decision):
    output = decision.get('hookSpecificOutput')
    if not isinstance(output, dict) or 'additionalContext' not in output:
        return None, None
    text = output['additionalContext']
    try:
        encoded = text.encode() if isinstance(text, str) else None
    except UnicodeEncodeError:
        encoded = None
    if encoded is None:
        runtime.event(task_id, session_id, 'runtime_hook_failed', {
            'hook': 'after_tool_batch', 'error': 'InvalidAdditionalContext',
        })
        return None, None
    if not text.strip():
        return None, None
    attachment = None
    if len(text) > TOOL_BATCH_CONTEXT_CHARS:
        preview = text[:TOOL_BATCH_CONTEXT_PREVIEW_CHARS]
        try:
            path = runtime.save_hook_context_file(session_id, encoded)
        except OSError as error:
            runtime.event(task_id, session_id, 'runtime_hook_failed', {
                'hook': 'after_tool_batch', 'error': type(error).__name__,
            })
            text = f'完整附加上下文保存失败。以下为开头预览。\n{preview}'
        else:
            attachment = (path, sha256(encoded).hexdigest())
            text = f'完整附加上下文已保存至 {path}。以下为开头预览。\n{preview}'
    return f'<system-reminder>\n工具批次 Hook 附加上下文：\n{_escape_reminder_tags(text)}\n</system-reminder>', attachment


async def emit_compaction_hook(hooks, runtime, task_id, session_id, name, **payload):
    results = await asyncio.gather(*(
        emit_observation(hooks, runtime, task_id, session_id, name, handler=handler,
                         timeout=COMPACTION_HOOK_TIMEOUT, **deepcopy(payload))
        for handler in hooks.observers(name)
    ))
    if name != 'before_compact':
        return None
    for result in results:
        if isinstance(result, dict) and result.get('decision') == 'block':
            return result
    instructions = []
    for result in results:
        if isinstance(result, str) and (text := result.strip()):
            if len(text) > COMPACTION_INSTRUCTION_CHARS:
                text = text[:COMPACTION_INSTRUCTION_CHARS] + '…[已截断]'
            instructions.append(text)
    return '\n\n'.join(instructions) or None


async def _emit_best_effort(hooks, runtime, task_id, session_id, name, *, timeout=None, handler=None, **payload):
    try:
        async with asyncio.timeout(timeout) as deadline:
            if handler is None:
                result = await hooks.emit(name, task_id=task_id, session_id=session_id, **payload)
            else:
                result = await hooks._invoke(handler, dict(task_id=task_id, session_id=session_id, **payload))
        when = deadline.when()
        if deadline.expired() or (when is not None and asyncio.get_running_loop().time() >= when):
            raise TimeoutError
        return result
    except Exception as error:
        runtime.event(task_id, session_id, 'runtime_hook_failed', {
            'hook': name,
            'error': type(error).__name__,
        })


__all__ = ['RuntimeHooks', 'emit_compaction_hook', 'emit_observation']
