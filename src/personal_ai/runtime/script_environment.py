"""在模型派发前固定脚本环境；线程只准备文件，授权和任务绑定由事件循环确认。"""

import asyncio
from dataclasses import replace
from hashlib import sha256
import os
from pathlib import Path
from threading import Event

from ..artifacts.script_environment import ScriptEnvironmentCache, ScriptEnvironmentError, ScriptEnvironmentCancelled
from ..capabilities.skill_shell import ScriptRuntime
from ..persistence.database import StateConflict


def script_launcher_identity():
    binary = Path('/usr/bin/bwrap').resolve(strict=True)
    kernel = os.uname()
    return {'path': str(binary), 'sha256': sha256(binary.read_bytes()).hexdigest(),
            'kernel': {'system': kernel.sysname, 'release': kernel.release, 'machine': kernel.machine}}


class RuntimeScriptEnvironments:
    def __init__(self, runtime):
        self.runtime = runtime
        self.cache = ScriptEnvironmentCache(Path(runtime.store.path).parent / 'script-environments')
        self._lock = asyncio.Lock()
        self._ready = {}
        self._generations = {}

    async def prepare(self, task_id, shell):
        async with self._lock:
            saved = self.runtime.script_runtime_binding(task_id)
            if saved is None and self.runtime.has_unfrozen_script_history(task_id):
                raise StateConflict('旧脚本执行没有冻结运行环境，不能补造原环境')
            configured = tuple((item.name, str(item.executable), tuple(map(str, item.libraries)))
                               for item in shell.runtimes)
            binding = saved or self._generations.get(configured)
            cancelled = Event()
            worker = asyncio.create_task(asyncio.to_thread(self._prepare, shell, binding, cancelled))
            try:
                binding, frozen = await asyncio.shield(worker)
            except asyncio.CancelledError:
                cancelled.set()
                while not worker.done():
                    try:
                        await asyncio.shield(worker)
                    except asyncio.CancelledError:
                        continue
                    except (ScriptEnvironmentError, OSError):
                        break
                try:
                    worker.result()
                except ScriptEnvironmentCancelled:
                    pass
                except (ScriptEnvironmentError, OSError) as error:
                    self.runtime.event(task_id, self.runtime.latest_session(task_id)['id'],
                                       'script_environment_cancel_cleanup_failed', {'error': type(error).__name__})
                raise
            self.runtime.bind_script_runtime(task_id, binding)
            self._ready[binding['digest']] = frozen
            if saved is None:
                self._generations[configured] = binding
            runtimes = tuple(ScriptRuntime(item['name'], Path(item['executable']),
                                          tuple(map(Path, item['libraries']))) for item in binding['runtimes'])
            return replace(shell, runtimes=runtimes, frozen_environment=frozen), binding

    def _prepare(self, shell, binding, cancelled):
        if cancelled.is_set():
            raise ScriptEnvironmentCancelled('运行环境准备已取消')
        launcher = script_launcher_identity()
        if binding is not None:
            if binding['launcher'] != launcher:
                raise ScriptEnvironmentError('隔离执行器或内核身份变化，不能复用原脚本环境')
            frozen = self._ready.get(binding['digest'])
            if frozen is None:
                frozen = self.cache.load(binding['digest'], cancelled=cancelled)
        else:
            runtimes = tuple(replace(item, executable=item.executable.resolve(strict=True))
                             for item in shell.runtimes)
            frozen = self.cache.capture(replace(shell, runtimes=runtimes).runtime_sources(), cancelled=cancelled)
            binding = {'digest': frozen.digest, 'launcher': launcher,
                       'runtimes': [{'name': item.name, 'executable': str(item.executable),
                                     'libraries': list(map(str, item.libraries))} for item in runtimes]}
        if cancelled.is_set():
            raise ScriptEnvironmentCancelled('运行环境准备已取消')
        if script_launcher_identity() != launcher:
            raise ScriptEnvironmentError('隔离执行器在准备期间变化')
        return binding, frozen
