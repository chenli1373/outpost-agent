import asyncio

from personal_ai.application.runtime_service import RuntimeService
from personal_ai.domain.calls import ModelTurn, ToolCall, ToolResult
from personal_ai.persistence.database import Store
from personal_ai.persistence.repositories.runtime import RuntimeStore


class UnknownThenDone:
    def __init__(self):
        self.calls = 0

    async def send(self, messages, tools):
        self.calls += 1
        if self.calls == 1:
            return ModelTurn(
                tool_calls=(ToolCall('call-1', 'bash', {'command': 'inspect'}),),
                stop_reason='tool_calls',
            )
        return ModelTurn(text='已继续完成', stop_reason='stop')


class UnknownGateway:
    def __init__(self):
        self.calls = 0

    async def execute(self, call, binding):
        self.calls += 1
        return ToolResult('unknown', '执行结果无法确认', side_effect='process')


def test_unknown_side_effect_waits_for_user_and_success_confirmation_does_not_replay_tool(tmp_path):
    async def run():
        state = tmp_path / 'state.sqlite3'
        runtime = RuntimeStore(Store(state))
        adapter = UnknownThenDone()
        gateway = UnknownGateway()
        service = RuntimeService(runtime, lambda: adapter, gateway_factory=lambda: gateway)
        handle = await service.submit('检查任务', mode='background')
        first = await service.wait(handle.task_id)
        await service.shutdown()
        runtime = RuntimeStore(Store(state))
        service = RuntimeService(runtime, lambda: adapter, gateway_factory=lambda: gateway)
        pending = service.status(handle.task_id)['pending_confirmation']
        assert not await service.resume_persisted(handle.task_id)
        resumed = await service.resolve_confirmation(handle.task_id, 'succeeded')
        assert resumed == handle
        assert await service.resolve_confirmation(handle.task_id, 'succeeded') is None
        second = await service.wait(handle.task_id)
        return first, second, pending, adapter.calls, gateway.calls, runtime

    first, second, pending, adapter_calls, gateway_calls, runtime = asyncio.run(run())
    assert first.status == 'awaiting_user'
    assert second.status == 'completed'
    assert pending['call_id'] == 'call-1'
    assert adapter_calls == 2
    assert gateway_calls == 1
    assert runtime.task(1)['status'] == 'completed'
    assert runtime.tool_calls(1)[0]['resolution'] == 'succeeded'
    assert any(event['type'] == 'awaiting_user' for event in runtime.events(1))
    assert any(event['type'] == 'confirmation_resolved' for event in runtime.events(1))


def test_background_confirmation_releases_the_only_execution_slot(tmp_path):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        gateway = UnknownGateway()
        waiting_adapter = UnknownThenDone()

        class IndependentAdapter:
            async def send(self, messages, tools):
                return ModelTurn(text='独立任务已完成')

        adapters = iter((waiting_adapter, IndependentAdapter()))
        service = RuntimeService(runtime, lambda: next(adapters), gateway_factory=lambda: gateway,
                                 max_concurrency=1)
        async with asyncio.timeout(5):
            waiting = await service.submit('等待工具结果确认', mode='background')
            assert (await service.wait(waiting.task_id)).status == 'awaiting_user'
            independent = await service.submit('独立任务', mode='background')
            assert (await service.wait(independent.task_id)).status == 'completed'
        assert runtime.task(waiting.task_id)['status'] == 'awaiting_user'
        assert service.status(waiting.task_id)['pending_confirmation']['call_id'] == 'call-1'
        assert waiting_adapter.calls == gateway.calls == 1

    asyncio.run(run())


def test_unknown_side_effect_failure_ends_without_resuming_model(tmp_path):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        adapter = UnknownThenDone()
        service = RuntimeService(runtime, lambda: adapter, gateway_factory=UnknownGateway)
        handle = await service.submit('检查任务')
        await service.wait(handle.task_id)
        resolved = await service.resolve_confirmation(handle.task_id, 'failed')
        assert await service.retry(handle.task_id) is None
        return resolved, runtime, adapter.calls

    resolved, runtime, adapter_calls = asyncio.run(run())
    assert resolved is not None
    assert runtime.task(1)['status'] == 'blocked'
    assert adapter_calls == 1


def test_confirmed_tool_cannot_be_repeated_with_a_new_call_id(tmp_path):
    class RepeatsTool(UnknownThenDone):
        async def send(self, messages, tools):
            self.calls += 1
            return ModelTurn(tool_calls=(ToolCall(f'call-{self.calls}', 'bash', {'command': 'inspect'}),))

    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        gateway = UnknownGateway()
        adapter = RepeatsTool()
        service = RuntimeService(runtime, lambda: adapter, gateway_factory=lambda: gateway, max_tool_calls=2)
        handle = await service.submit('检查任务')
        assert (await service.wait(handle.task_id)).status == 'awaiting_user'
        await service.resolve_confirmation(handle.task_id, 'succeeded')
        assert (await service.wait(handle.task_id)).status == 'blocked'
        assert gateway.calls == 1
        assert runtime.tool_calls(handle.task_id)[-1]['reason'] == 'tool_replay_blocked'
        assert runtime.task(handle.task_id)['tool_calls'] == 1

    asyncio.run(run())

