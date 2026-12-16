import asyncio

from personal_ai.application.background_tasks import BackgroundSupervisor


def test_supervisor_restarts_and_pauses_after_repeated_failures():
    async def run():
        supervisor = BackgroundSupervisor(max_failures=3, backoff=(0, 0, 0))
        calls = 0

        async def broken():
            nonlocal calls
            calls += 1
            raise OSError('network')

        supervisor.register('broken', broken)
        await asyncio.sleep(0.02)
        state = supervisor.snapshot()[0]
        assert calls == 3
        assert state['status'] == 'paused'
        assert state['consecutive_failures'] == 3
        assert state['last_error'] == 'OSError'
        await supervisor.stop()

    asyncio.run(run())


def test_supervisor_keeps_other_worker_alive_when_one_pauses():
    async def run():
        supervisor = BackgroundSupervisor(max_failures=2, backoff=(0, 0))
        healthy = 0

        async def broken():
            raise RuntimeError('broken')

        async def healthy_worker():
            nonlocal healthy
            while True:
                healthy += 1
                supervisor.heartbeat('healthy')
                await asyncio.sleep(0.001)

        supervisor.register('broken', broken)
        supervisor.register('healthy', healthy_worker)
        await asyncio.sleep(0.02)
        assert supervisor.snapshot()[0]['status'] == 'paused'
        assert healthy > 2
        assert supervisor.snapshot()[1]['status'] == 'running'
        await supervisor.stop()

    asyncio.run(run())
