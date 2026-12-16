"""通用后台任务监督器。

只管理长期循环的生命周期，不决定被监督业务的权限、重试语义或业务状态。
"""

import asyncio
from dataclasses import dataclass
from time import monotonic


@dataclass
class WorkerState:
    name: str
    status: str = 'starting'
    started_at: float | None = None
    heartbeat_at: float | None = None
    last_success_at: float | None = None
    consecutive_failures: int = 0
    restart_count: int = 0
    last_error: str | None = None
    stable_since: float | None = None
    next_restart_at: float | None = None


class BackgroundSupervisor:
    """监督长期 worker，避免单个循环静默退出。

    worker 只能通过取消正常停止。其他异常按退避策略重启，连续失败达到上限后暂停。
    """

    def __init__(self, *, max_failures=3, backoff=(1.0, 3.0, 10.0)):
        self.max_failures = max_failures
        self.backoff = tuple(backoff)
        self._factories = {}
        self._states = {}
        self._tasks = {}
        self._stopping = False

    def register(self, name, factory, *, enabled=True):
        if name in self._factories:
            raise ValueError(f'后台任务已登记：{name}')
        self._factories[name] = factory
        self._states[name] = WorkerState(name=name, status='disabled' if not enabled else 'registered')
        if enabled:
            self._tasks[name] = asyncio.create_task(self._run(name), name=f'outpost:{name}')

    async def _run(self, name):
        state = self._states[name]
        while not self._stopping:
            state.status = 'starting'
            state.started_at = monotonic()
            state.heartbeat_at = state.started_at
            state.next_restart_at = None
            state.stable_since = None
            try:
                await self._factories[name]()
                if self._stopping:
                    state.status = 'stopped'
                    return
                raise RuntimeError('后台循环意外结束')
            except asyncio.CancelledError:
                state.status = 'stopped' if self._stopping else 'cancelled'
                raise
            except Exception as error:
                state.consecutive_failures += 1
                state.restart_count += 1
                state.last_error = type(error).__name__
                if state.consecutive_failures >= self.max_failures:
                    state.status = 'paused'
                    state.next_restart_at = None
                    return
                delay = self.backoff[min(state.consecutive_failures - 1, len(self.backoff) - 1)]
                state.status = 'recovering'
                state.next_restart_at = monotonic() + delay
                await asyncio.sleep(delay)
            else:
                state.consecutive_failures = 0
                state.last_success_at = monotonic()

    def heartbeat(self, name):
        if name in self._states:
            now = monotonic()
            self._states[name].heartbeat_at = now
            self._states[name].last_success_at = now
            if self._states[name].stable_since is None:
                self._states[name].stable_since = now
            if self._states[name].status == 'starting':
                self._states[name].status = 'running'

    def task(self, name):
        return self._tasks.get(name)

    def tasks(self):
        return tuple(self._tasks.values())

    def snapshot(self):
        now = monotonic()
        return [{
            'name': state.name,
            'status': state.status,
            'started': state.started_at is not None,
            'heartbeat_age': round(now - state.heartbeat_at, 3) if state.heartbeat_at else None,
            'last_success_age': round(now - state.last_success_at, 3) if state.last_success_at else None,
            'consecutive_failures': state.consecutive_failures,
            'restart_count': state.restart_count,
            'last_error': state.last_error,
            'retry_in': round(max(0, state.next_restart_at - now), 3) if state.next_restart_at else None,
        } for state in self._states.values()]

    async def stop(self):
        self._stopping = True
        tasks = list(self._tasks.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
