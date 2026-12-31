"""后台循环监督：只恢复循环，不重放业务操作或授予权限。"""

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, time


async def supervised_thread(function, /, *args, **kwargs):
    """取消协程不能停止线程。让监督器在实际工作退出前仍能看见旧实例。"""
    job = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        await asyncio.gather(job, return_exceptions=True)
        raise


@dataclass
class WorkerState:
    name: str
    status: str = 'registered'
    started_at: float | None = None
    heartbeat_at: float | None = None
    last_success_at: float | None = None
    first_failure_at: float | None = None
    last_failure_at: float | None = None
    recovered_at: float | None = None
    consecutive_failures: int = 0
    restart_count: int = 0
    last_error: str | None = None
    business_failed: bool = False
    stable_since: float | None = None
    next_restart_at: float | None = None
    next_check_at: float | None = None
    previous_status: str | None = None
    persisted_at: float | None = None


class BackgroundSupervisor:
    """每个职责只允许一个活实例。以单调时钟监督，以墙钟记录历史。"""

    ATTENTION = frozenset({'paused', 'recovering', 'previously_interrupted', 'cancelled',
                           'cancelling', 'isolated', 'circuit_open', 'probing'})
    ACTIVE = frozenset({'starting', 'running', 'waiting', 'probing'})
    HISTORY = ('last_success_at', 'first_failure_at', 'last_failure_at', 'recovered_at')

    def __init__(self, *, max_failures=3, backoff=(1.0, 3.0, 10.0), state_path=None,
                 default_heartbeat_timeout=30.0, cancel_timeout=5.0, probe_interval=300.0,
                 stable_interval=30.0):
        self.max_failures = max_failures
        self.backoff = tuple(backoff)
        self.default_heartbeat_timeout = default_heartbeat_timeout
        self.cancel_timeout = cancel_timeout
        self.probe_interval = probe_interval
        self.stable_interval = stable_interval
        self.state_path = Path(state_path) if state_path else None
        self._factories = {}
        self._timeouts = {}
        self._states = {}
        self._tasks = {}
        self._workers = {}
        self._stopping = False
        self._saved = self._load()

    def _load(self):
        if self.state_path:
            try:
                data = json.loads(self.state_path.read_text())
                if isinstance(data, dict):
                    return data
            except (OSError, ValueError):
                pass
        return {}

    def _restore(self, name):
        saved = self._saved.pop(name, {})
        if not isinstance(saved, dict):
            return WorkerState(name)
        try:
            previous = saved.get('status')
            if previous in self.ACTIVE | {'recovering', 'cancelling', 'isolated'}:
                previous = 'previously_interrupted'
            error = saved.get('last_error')
            return WorkerState(name, previous_status=previous, persisted_at=saved.get('updated_at'),
                               restart_count=int(saved.get('restart_count', 0)),
                               consecutive_failures=int(saved.get('consecutive_failures', 0)),
                               last_error=error if isinstance(error, str) and error.isidentifier() else None,
                               **{k: float(saved[k]) for k in self.HISTORY if saved.get(k) is not None})
        except (TypeError, ValueError, OverflowError):
            return WorkerState(name)

    def _persist(self):
        if not self.state_path:
            return
        now = time()
        data = {name: {**{k: getattr(state, k) for k in self.HISTORY},
                       'status': state.status, 'consecutive_failures': state.consecutive_failures,
                       'restart_count': state.restart_count, 'last_error': state.last_error,
                       'updated_at': now} for name, state in self._states.items()}
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.state_path.with_suffix(self.state_path.suffix + '.tmp')
            temporary.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True))
            temporary.replace(self.state_path)
        except OSError:
            # 诊断状态文件不能阻止业务继续运行。
            return

    def _status(self, state, status):
        if state.status != status:
            state.status = status
            self._persist()

    def register(self, name, factory, *, enabled=True, heartbeat_timeout=None):
        if name in self._factories:
            raise ValueError(f'后台任务已登记：{name}')
        self._factories[name] = factory
        self._timeouts[name] = self.default_heartbeat_timeout if heartbeat_timeout is None else heartbeat_timeout
        state = self._states[name] = self._restore(name)
        if enabled:
            self._launch(name)
        else:
            state.status = 'disabled'
        self._persist()

    def _launch(self, name):
        self._tasks[name] = asyncio.create_task(self._run(name), name=f'outpost:{name}')

    async def _invoke(self, name):
        await self._factories[name]()

    def _retire(self, worker):
        if not worker.cancelled():
            worker.exception()  # 隔离后迟到的异常也必须被消费。

    async def _cancel(self, state, worker):
        self._status(state, 'cancelling')
        worker.cancel()
        done, _ = await asyncio.wait((worker,), timeout=self.cancel_timeout)
        if not done:
            self._status(state, 'isolated')
        return bool(done)

    async def _watch(self, state, worker):
        timeout = self._timeouts[state.name]
        while not worker.done():
            remaining = state.heartbeat_at + timeout - monotonic() if timeout else None
            if remaining is not None and remaining <= 0:
                return 'heartbeat_timeout'
            await asyncio.wait((worker,), timeout=remaining)
        if worker.cancelled():
            return 'worker_cancelled'
        error = worker.exception()
        return type(error).__name__ if error else 'unexpected_exit'

    async def _run(self, name):
        state = self._states[name]
        while not self._stopping:
            if state.started_at is not None:
                state.restart_count += 1
            state.started_at = state.heartbeat_at = monotonic()
            state.next_check_at = state.next_restart_at = state.stable_since = None
            self._status(state, 'probing' if state.consecutive_failures >= self.max_failures else 'starting')
            worker = self._workers[name] = asyncio.create_task(self._invoke(name), name=f'outpost-worker:{name}')
            worker.add_done_callback(self._retire)
            try:
                failure = await self._watch(state, worker)
            except asyncio.CancelledError:
                if worker.done() or await self._cancel(state, worker):
                    self._status(state, 'stopped' if self._stopping else 'cancelled')
                raise
            if self._stopping:
                return
            state.last_error = failure
            state.last_failure_at = time()
            state.first_failure_at = state.first_failure_at or state.last_failure_at
            state.consecutive_failures += 1
            state.next_check_at = None
            if not worker.done() and not await self._cancel(state, worker):
                # 隔离期间可随时停止监督，不向旧实例二次注入取消。
                if not self._stopping:
                    await asyncio.wait((worker,))
            if self._stopping:
                return
            if failure in {'PermissionError', 'ValueError', 'TypeError', 'NotImplementedError'}:
                self._status(state, 'paused')
                return
            open_circuit = state.consecutive_failures >= self.max_failures
            delay = self.probe_interval if open_circuit else self.backoff[min(state.consecutive_failures, len(self.backoff)) - 1]
            state.next_restart_at = monotonic() + delay
            self._status(state, 'circuit_open' if open_circuit else 'recovering')
            await asyncio.sleep(delay)

    def heartbeat(self, name):
        state = self._states.get(name)
        if not state or state.status not in self.ACTIVE:
            return
        now = state.heartbeat_at = monotonic()
        state.next_check_at = None
        state.stable_since = state.stable_since or now
        if state.consecutive_failures and now - state.stable_since >= self.stable_interval:
            state.consecutive_failures = 0
            state.recovered_at = time()
            self._persist()
        self._status(state, 'running')

    def next_tick(self, name, delay):
        # 高频通道只更新内存中的下次检查，不为每一轮轮询重写监督器状态文件。
        self.heartbeat(name)
        state = self._states.get(name)
        if state and state.status in self.ACTIVE:
            state.next_check_at = state.heartbeat_at + max(0, delay)

    def set_next_check(self, name, delay):
        state = self._states.get(name)
        if state and state.status in self.ACTIVE:
            self.heartbeat(name)
            state.next_check_at = state.heartbeat_at + max(0, float(delay))
            self._status(state, 'waiting')

    def business_failure(self, name, failed=True):
        state = self._states.get(name)
        if state and state.status in self.ACTIVE:
            state.business_failed = failed

    def succeeded(self, name):
        state = self._states.get(name)
        if state and state.status in self.ACTIVE:
            state.business_failed = False
            state.last_success_at = time()
            self._persist()

    def restart(self, name=None):
        if self._stopping:
            return []
        restarted = []
        for item in ([name] if name else self._factories):
            state = self._states.get(item)
            if not state or state.status == 'disabled':
                continue
            if any(task and not task.done() for task in (self._tasks.get(item), self._workers.get(item))):
                continue
            self._status(state, 'registered')
            self._launch(item)
            restarted.append(item)
        return restarted

    def task(self, name):
        return self._tasks.get(name)

    def tasks(self):
        return tuple(self._tasks.values())

    def snapshot(self):
        now, wall = monotonic(), time()
        return [{
            'name': state.name, 'status': state.status, 'previous_status': state.previous_status,
            'started': state.started_at is not None,
            'heartbeat_age': round(now - state.heartbeat_at, 3) if state.heartbeat_at else None,
            'last_success_age': round(max(0, wall - state.last_success_at), 3) if state.last_success_at else None,
            **{k: getattr(state, k) for k in self.HISTORY},
            'consecutive_failures': state.consecutive_failures, 'restart_count': state.restart_count,
            'last_error': state.last_error, 'business_failed': state.business_failed,
            'retry_in': round(max(0, state.next_restart_at - now), 3) if state.next_restart_at else None,
            'next_check_in': round(max(0, state.next_check_at - now), 3) if state.next_check_at else None,
            'previously_interrupted': state.previous_status == 'previously_interrupted',
        } for state in self._states.values()]

    async def stop(self):
        self._stopping = True
        for name, task in self._tasks.items():
            if not task.done() and self._states[name].status != 'cancelling':
                task.cancel()
        await asyncio.gather(*self.tasks(), return_exceptions=True)
        for state in self._states.values():
            state.next_restart_at = state.next_check_at = None
            if state.status not in {'disabled', 'paused', 'isolated'}:
                state.status = 'stopped'
        self._persist()


class ChannelClock:
    """一次唤醒广播给所有订阅者。通道忙时合并信号，不清除别人的待处理唤醒。"""

    def __init__(self):
        self._pulse = asyncio.Event()

    def set(self):
        pulse, self._pulse = self._pulse, asyncio.Event()
        pulse.set()

    def register(self, supervisor, name, tick, *, interval, timeout=120, on_wake=True):
        async def monitor():
            while True:
                pulse = self._pulse
                supervisor.heartbeat(name)
                await tick()
                supervisor.next_tick(name, interval)
                if not on_wake:
                    await asyncio.sleep(interval)
                elif pulse.is_set():
                    await asyncio.sleep(0)
                else:
                    try:
                        async with asyncio.timeout(interval):
                            await pulse.wait()
                    except TimeoutError:
                        pass

        supervisor.register(name, monitor, heartbeat_timeout=max(timeout, interval + 10))
