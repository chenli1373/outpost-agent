"""Local state volume budget. Never count SQLite free pages as filesystem headroom."""
from collections import deque
import logging
import shutil
import time


RESERVE = 64 * 1024**2
logger = logging.getLogger(__name__)


def backup_space(size):
    return size * 2 + RESERVE


def budget(size, free, growth=0):
    # 以现有快照的临时空间需求为单位；趋势仅提前预警，不根据预测停服。
    needed = backup_space(size)
    if free < size + RESERVE:
        level = 'danger'
    elif free < needed:
        level = 'maintenance'
    elif free < 2 * needed + growth:
        level = 'warning'
    else:
        level = 'normal'
    return dict(level=level, backup_required_bytes=needed, reserve_bytes=size + RESERVE,
                recent_growth_bytes=growth)


class StorageMonitor:
    """Bounded, process-local trend; the maintenance lane owns sampling."""
    def __init__(self, state):
        self.state = state
        self.samples = deque(maxlen=61)
        self.next_check = 0
        self.level = 'unknown'

    @property
    def restricted(self):
        return self.level == 'danger'

    @property
    def growth(self):
        return max(0, self.samples[-1][1] - self.samples[0][1]) if self.samples else 0

    def sample(self):
        now = time.monotonic()
        if now < self.next_check:
            return False
        try:
            size = (self.state / 'tickets.sqlite3').stat().st_size
            free = shutil.disk_usage(self.state).free
        except OSError:
            self.next_check = now + 15
            logger.warning('无法核对存储空间，保留上次水位')
            return False
        while self.samples and self.samples[0][0] < now - 3600:
            self.samples.popleft()
        self.samples.append((now, size))
        level = budget(size, free, self.growth)['level']
        if self.level != level and (level != 'normal' or self.level != 'unknown'):
            logger.warning('本机存储水位变化：%s → %s', self.level, level)
        self.level = level
        self.next_check = now + 60
        return True
