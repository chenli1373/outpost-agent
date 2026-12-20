"""统一的单轮 Pi Agent Loop 适配。

后台结构化模型任务也必须经过同一套 AgentLoop 生命周期；它们使用无工具、
短生命周期的 Runtime 会话，不会暴露成用户可见持久任务。
"""

from .runner import PiRunner, WorkerError
from ...runtime.context import ContextBudget
from ...domain.usage import TokenUsage
from ...domain.calls import ModelTurn


async def run_single_turn(*, store, runner: PiRunner, prompt: str, model: str):
    """通过应用层 AgentLoop 执行一个无工具单轮模型任务。

    返回 `(text, tokens, tokens_partial, token_usage)`。Runtime 行只在本次调用
    生命周期内存在，供 AgentLoop 记录统一的上下文和失败状态，完成后立即清理。
    """
    from ...capabilities import ToolRegistry
    from ...persistence.repositories.runtime import RuntimeStore
    from ...runtime.engine import AgentLoop

    runtime = RuntimeStore(store)
    try:
        budget = await runner.budget()
    except (WorkerError, OSError, KeyError, ValueError):
        # Fixture/subclass runners used by internal deterministic tests expose
        # the same `run` contract but do not implement Pi's probe exchange.
        # Their real dispatch still goes through AgentLoop; only the probe has
        # a conservative local fallback.
        budget = ContextBudget(128_000, 8_192, None)
    task_id = runtime.create_task(
        'ephemeral model turn', mode='interactive', model_call_limit=1,
        tool_call_limit=0, tool_proposal_limit=0,
        context_chars_limit=budget.context_window,
        model_selection={'model': model, 'context_window': budget.context_window,
                         'max_output_tokens': budget.output_reserve},
        notify_completion=False, session_name='ephemeral-model-turn',
    )
    session_id = runtime.create_session(task_id)
    class DirectPiAdapter:
        async def send(self, messages, tools):
            user = next((message.content for message in reversed(messages) if message.role == 'user'), prompt)
            result = await runner.run(user, lambda: None)
            return ModelTurn(text=result.text, stop_reason='stop', tokens=result.tokens,
                             tokens_partial=result.tokens_partial, token_usage=result.token_usage)

    adapter = DirectPiAdapter()
    loop = AgentLoop(adapter, runtime, registry=ToolRegistry(), max_turns=1,
                     max_context_chars=budget.context_window)
    try:
        result = await loop.run(task_id, session_id, prompt)
        if result.status != 'completed' or not result.text:
            raise RuntimeError(f'AgentLoop did not complete: {result.reason or result.status}')
        call = runtime.model_calls(task_id)[-1]
        usage = call.get('token_usage')
        return result.text, call.get('tokens'), bool(call.get('tokens_partial')), (
            TokenUsage.model_validate(usage) if usage is not None else None)
    finally:
        close = getattr(adapter, 'close', None)
        if close is not None:
            await close()
        with store.session() as db:
            RuntimeStore.purge_interactive(db, [task_id])
