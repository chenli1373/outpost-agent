"""Pi 请求级故障隔离。仅按运行目录、供应商、模型共享，不保存请求和凭据。"""
import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
import logging
from math import ceil
from random import uniform
from weakref import WeakKeyDictionary

from ...domain.calls import TRANSIENT_PROVIDER_ERRORS


logger = logging.getLogger(__name__)
_by_loop = WeakKeyDictionary()


@dataclass
class ProviderHealth:
    failures: int = 0
    reopen: float = 0
    probing: bool = False
    reason: str = ''
    generation: int = 0
    last_failure: float = 0

    def fail(self, now, reason, delay):
        if not self.reopen and now - self.last_failure > 60:
            self.failures = 0
        self.last_failure = now
        self.failures += 1
        self.reason = reason
        # 短暂限流也须约束同时使用同一服务的其它角色，不让独立重试叠加。
        if self.failures >= 3:
            delay = max(delay, min(300, 15 * 2 ** min(self.failures - 3, 5)))
        if self.reopen and not delay:
            # 限流后首次探测仍不可用，即使未提供新等待值也不能并发放行。
            delay = 15
        if delay:
            self.reopen = now + delay
            self.generation += 1
            logger.warning('模型服务暂缓请求，原因 %s，等待 %s 秒', reason, delay)
        return delay

    def reset(self):
        if self.reopen:
            logger.info('模型服务探测成功，恢复请求')
        self.failures = 0
        self.reopen = 0
        self.reason = ''


@contextmanager
def provider_request(runner, error_type):
    # 同一事件循环内准入与更新不让出执行权，不跨网络调用持锁。
    loop = asyncio.get_running_loop()
    key = (runner.state, runner.provider, runner.model)
    health = _by_loop.setdefault(loop, {}).setdefault(key, ProviderHealth())
    if health.probing or health.reopen > loop.time():
        wait = max(1, ceil(health.reopen - loop.time()))
        raise error_type('模型服务正在恢复，稍后再试', reason=health.reason, retry_after=wait, deferred=True)
    probe = bool(health.reopen)
    health.probing = probe
    generation = health.generation
    try:
        yield
    except error_type as error:
        if generation == health.generation:
            if error.reason in TRANSIENT_PROVIDER_ERRORS or error.reason == 'timeout':
                cooldown = health.fail(loop.time(), error.reason, error.retry_after or 0)
                if cooldown:
                    error.retry_after = cooldown
            elif error.reason.startswith('provider_') or error.reason == 'output_limit':
                health.reset()
        elif error.retry_after:
            # 迟到回包不能解除新熔断，也不能缩短其他在途请求收到的 Retry-After。
            until = loop.time() + error.retry_after
            if until > health.reopen:
                health.reopen = until
                health.reason = error.reason
                health.generation += 1
        raise
    else:
        if generation == health.generation:
            health.reset()
    finally:
        if probe:
            health.probing = False


def retry_delay(error, remaining):
    if error.deferred or error.reason not in TRANSIENT_PROVIDER_ERRORS:
        return None
    wait = (error.retry_after or 1) + uniform(0, 0.5)
    # 长等待由共享准入控制，不能把交互槽位一直占住。
    return wait if wait <= 15 and wait < remaining else None
