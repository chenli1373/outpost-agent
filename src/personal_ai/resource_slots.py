"""Runtime 回合共享并发额度；维护和可能改变共享资源的回合独占。"""

import asyncio
from dataclasses import dataclass


@dataclass(frozen=True)
class _QueueCredit:
    arrived: float
    waited: float


@dataclass(eq=False)
class _Request:
    task_id: int | None
    exclusive: bool
    priority: int
    arrived: float
    ready: asyncio.Future
    credit: _QueueCredit | None

    def age(self, now):
        return now - self.arrived + (self.credit.waited if self.credit else 0)

    @property
    def first_arrival(self):
        return self.credit.arrived if self.credit else self.arrived


class ExecutionSlots:
    # 每等待一段时间提升一级。最高级仍按原到达顺序，不重置已等待的时间。
    aging_seconds = 30

    def __init__(self, capacity=2):
        if capacity < 1:
            raise ValueError('capacity must be positive')
        self.capacity = capacity
        self._queue = []
        self._active = 0
        self._exclusive = False

    def locked(self):
        return bool(self._active or self._queue)

    def wait_reason(self, exclusive, *, scheduled=()):
        if (self._exclusive or any(scheduled) or (exclusive and (self._active or scheduled))
                or any(r.exclusive for r in self._queue)):
            return '等待共享资源释放'
        if self._queue or self._active + len(scheduled) >= self.capacity:
            return '等待执行槽位'
        return None

    def reprioritize(self, task_id, priority):
        for request in self._queue:
            if request.task_id == task_id:
                request.priority = priority
        self._dispatch()

    def _dispatch(self):
        # 同一事件循环内先预留再唤醒，独占请求排到队首后不再放入后续读者。
        while self._queue and not self._exclusive and self._active < self.capacity:
            now = asyncio.get_running_loop().time()
            def rank(request):
                level = min(1, request.priority + int(request.age(now) / self.aging_seconds))
                return level, -request.first_arrival

            request = max(self._queue, key=rank)
            if request.ready.cancelled():
                self._queue.remove(request)
                continue
            if request.exclusive and self._active:
                break
            self._queue.remove(request)
            self._active += 1
            self._exclusive = request.exclusive
            request.ready.set_result(_QueueCredit(request.first_arrival, request.age(now)))

    async def acquire(self, *, exclusive=True, waiting=None, task_id=None, priority=0, credit=None):
        loop = asyncio.get_running_loop()
        request = _Request(task_id, exclusive, priority, loop.time(), loop.create_future(), credit)
        reason = self.wait_reason(exclusive)
        self._queue.append(request)
        self._dispatch()
        try:
            if not request.ready.done() and waiting:
                waiting(reason or '等待执行槽位')
            return await request.ready
        except BaseException:
            if request in self._queue:
                self._queue.remove(request)
                self._dispatch()
            elif not request.ready.cancelled():
                # 唤醒与协程实际恢复之间也可能收到取消。
                self.release()
            raise

    def release(self):
        if not self._active:
            raise RuntimeError('执行槽位未被占用')
        self._active -= 1
        self._exclusive = False
        self._dispatch()

    async def __aenter__(self):
        await self.acquire()
        return self

    async def __aexit__(self, *exc):
        self.release()
