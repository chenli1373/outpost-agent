"""Runtime 回合共享并发额度；维护和可能改变共享资源的回合独占。"""

import asyncio


class ExecutionSlots:
    def __init__(self, capacity=2):
        if capacity < 1:
            raise ValueError('capacity must be positive')
        self.capacity = capacity
        self._entry = asyncio.Lock()
        self._permits = asyncio.BoundedSemaphore(capacity)
        self._active = 0
        self._exclusive = False

    def locked(self):
        # 调度器只在没有执行中或正在认领的回合时发起维护。
        return bool(self._active or self._entry.locked())

    def wait_reason(self, exclusive):
        if self._entry.locked() or self._permits.locked() or exclusive and self._active:
            return '等待共享资源释放' if exclusive or self._exclusive else '等待执行槽位'
        return None

    async def acquire(self, *, exclusive=True, waiting=None):
        # 只有队首可领取许可。独占者等待读者排空时，新读者不能插队。
        if waiting and (reason := self.wait_reason(exclusive)):
            waiting(reason)
        async with self._entry:
            count = 0
            try:
                for _ in range(self.capacity if exclusive else 1):
                    await self._permits.acquire()
                    count += 1
            except BaseException:
                for _ in range(count):
                    self._permits.release()
                raise
            self._active += 1
            self._exclusive = exclusive

    def release(self):
        if not self._active:
            raise RuntimeError('执行槽位未被占用')
        self._active -= 1
        for _ in range(self.capacity if self._exclusive else 1):
            self._permits.release()
        self._exclusive = False

    async def __aenter__(self):
        await self.acquire()
        return self

    async def __aexit__(self, *exc):
        self.release()


def requires_exclusive_turn(permission, *, private_delivery=None):
    # 按真实授权上界而非模型声称的操作划分。Pi 可在同一回合追加工具，
    # 无法证明全程只读时不做读锁升级，以免两个读者互等。
    if permission is None:
        return False
    # 仅能在本任务专属目录新建文件的回合不会修改共享原件。覆盖审批仍由调用方独占。
    if (private_delivery is not None and permission.project_root is None and not permission.project_grant
            and not permission.skill_scripts and permission.capabilities == {'artifact.write'}
            and permission.write_roots == {str(private_delivery)} and permission.effective_state == 'authorized'):
        try:
            return private_delivery.resolve(strict=True) != private_delivery or not private_delivery.is_dir()
        except (OSError, RuntimeError):
            return True
    return bool((permission.project_root is not None and not permission.project_read_only)
                or permission.project_grant or permission.skill_scripts
                or permission.capabilities - {'document.read', 'network.read', 'skill.load'})
