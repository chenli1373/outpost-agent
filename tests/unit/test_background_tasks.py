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


def test_supervisor_detects_stalled_worker_and_persists_state(tmp_path):
    async def run():
        path = tmp_path / 'background-workers.json'
        supervisor = BackgroundSupervisor(max_failures=1, backoff=(0,), state_path=path,
                                          default_heartbeat_timeout=0.01)

        async def stalled():
            await asyncio.Future()

        supervisor.register('stalled', stalled)
        await asyncio.sleep(0.04)
        state = supervisor.snapshot()[0]
        assert state['status'] == 'paused'
        assert state['last_error'] == 'RuntimeError'
        assert path.is_file()
        await supervisor.stop()

        restored = BackgroundSupervisor(state_path=path)
        assert restored.snapshot()[0]['previously_interrupted'] is False
        restored.register('stalled', stalled, enabled=False)
        assert restored.snapshot()[0]['status'] == 'disabled'

    asyncio.run(run())


def test_supervisor_marks_previous_running_worker_after_restart(tmp_path):
    path = tmp_path / 'background-workers.json'
    path.write_text('{"scheduler":{"status":"running","consecutive_failures":0,"restart_count":1}}')
    supervisor = BackgroundSupervisor(state_path=path)
    supervisor.register('scheduler', lambda: asyncio.sleep(1), enabled=False)
    row = supervisor.snapshot()[0]
    assert row['previous_status'] == 'previously_interrupted'
    assert row['previously_interrupted'] is True


def test_supervisor_restart_resumes_paused_worker():
    async def run():
        supervisor = BackgroundSupervisor(max_failures=1, backoff=(0,))
        attempts = 0
        async def broken_once():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError('temporary')
            while True:
                supervisor.heartbeat('worker')
                await asyncio.sleep(0.001)
        supervisor.register('worker', broken_once)
        await asyncio.sleep(0.01)
        assert supervisor.snapshot()[0]['status'] == 'paused'
        assert supervisor.restart('worker') == ['worker']
        await asyncio.sleep(0.01)
        assert supervisor.snapshot()[0]['status'] == 'running'
        await supervisor.stop()
    asyncio.run(run())
