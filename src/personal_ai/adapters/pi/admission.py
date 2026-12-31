"""Bound concurrent Pi work across model aliases in one service event loop."""
import asyncio
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from weakref import WeakKeyDictionary

from ...resource_slots import ExecutionSlots


# Keep both foreground conversations independent. Policy review may be awaited
# inside a busy turn and must never queue behind the operation it is reviewing.
_CAPACITY = {'main': 1, 'companion': 1, 'approval': 1, 'background': 2, 'probe': 2}
_pools = WeakKeyDictionary()
_lane = ContextVar('model_lane', default=('background', 0))


@contextmanager
def model_lane(lane, *, priority=0):
    token = _lane.set((lane, priority))
    try:
        yield
    finally:
        _lane.reset(token)


@asynccontextmanager
async def model_admission(*, probe=False):
    lane, priority = _lane.get()
    if probe:
        lane = 'probe'
    if lane == 'runtime':
        # Runtime already holds the shared execution slot for this turn. A
        # second queue here would deadlock pause/resume at a tool barrier.
        yield
        return
    loop = asyncio.get_running_loop()
    pools = _pools.setdefault(loop, {})
    if lane not in pools:
        pools[lane] = ExecutionSlots(_CAPACITY[lane])
    slots = pools[lane]
    await slots.acquire(exclusive=False, priority=priority)
    try:
        yield
    finally:
        slots.release()
