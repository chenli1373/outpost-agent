"""通用后台任务监督器。

只管理长期循环的生命周期，不决定被监督业务的权限、重试语义或业务状态。
"""

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, time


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
    previous_status: str | None = None
    persisted_at: float | None = None


class BackgroundSupervisor:
    """监督长期 worker，避免单个循环静默退出。

    worker 只能通过取消正常停止。其他异常按退避策略重启，连续失败达到上限后暂停。
    心跳超时会终止当前 worker 实例，按同一恢复策略处理。关键状态以脱敏 JSON 保存，
    供重启后的状态说明使用，不把内存中的 monotonic 时间写入磁盘。
    """

    def __init__(self, *, max_failures=3, backoff=(1.0, 3.0, 10.0), state_path=None,
                 default_heartbeat_timeout=30.0):
        self.max_failures = max_failures
        self.backoff = tuple(backoff)
        self.default_heartbeat_timeout = default_heartbeat_timeout
        self.state_path = Path(state_path) if state_path else None
        self._factories = {}
        self._configs = {}
        self._states = {}
        self._tasks = {}
        self._stopping = False
        self._load()

    def _load(self):
        if not self.state_path or not self.state_path.is_file():
            return
        try:
            data = json.loads(self.state_path.read_text())
            if not isinstance(data, dict):
                return
            for name, saved in data.items():
                if not isinstance(saved, dict):
                    continue
                self._states[name] = WorkerState(
                    name=name, status='previously_interrupted' if saved.get('status') in {'running', 'starting', 'recovering'} else saved.get('status', 'registered'),
                    consecutive_failures=int(saved.get('consecutive_failures', 0)),
                    restart_count=int(saved.get('restart_count', 0)),
                    last_error=saved.get('last_error'),
                    previous_status=saved.get('status'),
                    persisted_at=saved.get('updated_at'),
                )
        except (OSError, ValueError, TypeError):
            return

    def _persist(self):
        if not self.state_path:
            return
        data = {}
        for name, state in self._states.items():
            data[name] = {
                'status': state.status,
                'consecutive_failures': state.consecutive_failures,
                'restart_count': state.restart_count,
                'last_error': state.last_error,
                'updated_at': time(),
            }
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.state_path.with_suffix(self.state_path.suffix + '.tmp')
            temporary.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True))
            temporary.replace(self.state_path)
        except OSError:
            # 状态文件不能阻止后台业务继续运行。
            return

    def _set_status(self, state, status, *, error=None):
        changed = state.status != status or (error is not None and state.last_error != error)
        state.status = status
        if error is not None:
            state.last_error = error
        if changed:
            self._persist()

    def register(self, name, factory, *, enabled=True, heartbeat_timeout=None):
        if name in self._factories:
            raise ValueError(f'后台任务已登记：{name}')
        self._factories[name] = factory
        self._configs[name] = {'heartbeat_timeout': self.default_heartbeat_timeout if heartbeat_timeout is None else heartbeat_timeout}
        state = self._states.setdefault(name, WorkerState(name=name))
        if state.status == 'previously_interrupted':
            state.previous_status = 'previously_interrupted'
        else:
            state.status = 'disabled' if not enabled else 'registered'
        self._persist()
        if enabled:
            self._tasks[name] = asyncio.create_task(self._run(name), name=f'outpost:{name}')

    async def _run(self, name):
        state = self._states[name]
        while not self._stopping:
            self._set_status(state, 'starting')
            state.started_at = monotonic()
            state.heartbeat_at = state.started_at
            state.next_restart_at = None
            state.stable_since = None
            worker = asyncio.create_task(self._factories[name](), name=f'outpost-worker:{name}')
            failure = None
            timeout = self._configs[name]['heartbeat_timeout']
            try:
                while not worker.done():
                    wait_timeout = min(1.0, timeout) if timeout else None
                    done, _ = await asyncio.wait((worker,), timeout=wait_timeout)
                    if done:
                        break
                    if timeout and monotonic() - (state.heartbeat_at or state.started_at) > timeout:
                        failure = RuntimeError('heartbeat_timeout')
                        worker.cancel()
                        await asyncio.gather(worker, return_exceptions=True)
                        break
                if failure is None:
                    if worker.cancelled():
                        raise asyncio.CancelledError
                    failure = worker.exception() or RuntimeError('后台循环意外结束')
            except asyncio.CancelledError:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
                self._set_status(state, 'stopped' if self._stopping else 'cancelled')
                raise
            except Exception as error:
                failure = error
            if self._stopping:
                self._set_status(state, 'stopped')
                return
            state.consecutive_failures += 1
            state.restart_count += 1
            state.last_error = type(failure).__name__
            if state.consecutive_failures >= self.max_failures:
                self._set_status(state, 'paused')
                state.next_restart_at = None
                return
            delay = self.backoff[min(state.consecutive_failures - 1, len(self.backoff) - 1)]
            self._set_status(state, 'recovering')
            state.next_restart_at = monotonic() + delay
            await asyncio.sleep(delay)

    def set_next_check(self, name, delay):
        if name in self._states:
            state = self._states[name]
            state.heartbeat_at = monotonic()
            state.last_success_at = state.heartbeat_at
            state.next_restart_at = state.heartbeat_at + max(0, float(delay))
            self._persist()

    def heartbeat(self, name):
        if name in self._states:
            now = monotonic()
            state = self._states[name]
            state.heartbeat_at = now
            state.last_success_at = now
            if state.stable_since is None:
                state.stable_since = now
            if state.status == 'starting':
                self._set_status(state, 'running')
            # 连续稳定运行后清除瞬时故障计数，但保留历史重启次数和最近错误。
            if state.consecutive_failures and state.stable_since and now - state.stable_since >= 30:
                state.consecutive_failures = 0
                self._persist()

    def restart(self, name=None):
        """恢复指定或全部已暂停的 worker，不重复启动仍在运行的实例。"""
        names = [name] if name else list(self._factories)
        restarted = []
        for item in names:
            if item not in self._factories:
                continue
            task = self._tasks.get(item)
            if task is not None and not task.done():
                continue
            state = self._states[item]
            state.status = 'registered'
            state.consecutive_failures = 0
            state.next_restart_at = None
            self._tasks[item] = asyncio.create_task(self._run(item), name=f'outpost:{item}')
            restarted.append(item)
        if restarted:
            self._persist()
        return restarted

    def task(self, name):
        return self._tasks.get(name)

    def tasks(self):
        return tuple(self._tasks.values())

    def snapshot(self):
        now = monotonic()
        return [{
            'name': state.name,
            'status': state.status,
            'previous_status': state.previous_status,
            'started': state.started_at is not None,
            'heartbeat_age': round(now - state.heartbeat_at, 3) if state.heartbeat_at else None,
            'last_success_age': round(now - state.last_success_at, 3) if state.last_success_at else None,
            'consecutive_failures': state.consecutive_failures,
            'restart_count': state.restart_count,
            'last_error': state.last_error,
            'retry_in': round(max(0, state.next_restart_at - now), 3) if state.next_restart_at else None,
            'previously_interrupted': state.previous_status == 'previously_interrupted',
        } for state in self._states.values()]

    async def stop(self):
        self._stopping = True
        tasks = list(self._tasks.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for state in self._states.values():
            if state.status not in {'disabled', 'paused'}:
                state.status = 'stopped'
        self._persist()
