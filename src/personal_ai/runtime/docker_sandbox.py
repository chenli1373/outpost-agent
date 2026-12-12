"""Docker + gVisor 执行阶段。调用方负责命令授权及任务目录的材料交接。"""

import asyncio
from collections.abc import Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import re
from uuid import uuid4


class SandboxError(RuntimeError):
    pass


@dataclass(frozen=True)
class SandboxResult:
    exit_code: int
    output: str
    truncated: bool


class DockerSandbox:
    """一个 Runtime 共用一个队列。执行阶段退出时释放名额和容器。"""

    def __init__(self, image: str, *, state: Path):
        if not re.fullmatch(r'sha256:[a-f0-9]{64}', image):
            raise ValueError('沙箱必须使用固定的本地 Docker 镜像 ID')
        self.image = image
        self._owner_label = 'org.outpost.sandbox-owner=' + sha256(os.fsencode(state.resolve())).hexdigest()
        self._checked_previous_containers = False
        self._slot = asyncio.Lock()
        self._cleanup_pending = None

    @staticmethod
    async def _docker(*args, timeout):
        # 明确连接本地服务，且不把模型、微信或宿主的 Docker 环境变量交给进程。
        process = await asyncio.create_subprocess_exec(
            '/usr/bin/docker', '--host', 'unix:///var/run/docker.sock', *args,
            env={'PATH': '/usr/bin:/bin', 'DOCKER_CONFIG': '/proc/self/fd'}, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        output = bytearray()
        truncated = False
        try:
            async with asyncio.timeout(timeout):
                while chunk := await process.stdout.read(8192):
                    remaining = 65536 - len(output)
                    output.extend(chunk[:remaining])
                    truncated |= len(chunk) > remaining
                code = await process.wait()
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                # 持续读空管道，避免 asyncio 等待被暂停的管道传输。
                await process.communicate()
        return SandboxResult(code, output.decode('utf-8', errors='replace'), truncated)

    @asynccontextmanager
    async def phase(self, directory: Path, *, authorize):
        """挂载 Runtime 已隔离的 inputs、work、outputs 三个同级目录。"""
        if os.getuid() == 0:
            raise SandboxError('任务沙箱需要以普通系统用户运行 Outpost')
        mounts = []
        directory = Path(directory)
        for name in ('inputs', 'work', 'outputs'):
            path = directory / name
            if (not path.is_absolute() or path.resolve(strict=True) != path or not path.is_dir()
                    or any(char in str(path) for char in ',\r\n"')):
                raise SandboxError(f'沙箱目录 {name} 无法安全挂载')
            mode = ',readonly' if name == 'inputs' else ''
            mounts.extend(('--mount', f'type=bind,source={path},target=/{name}{mode}'))
        async with self._slot:
            if not authorize():
                raise SandboxError('任务命令授权已失效')
            if not self._checked_previous_containers:
                await self._recover_containers()
            if self._cleanup_pending is not None:
                await self._remove(self._cleanup_pending)
            if not authorize():
                raise SandboxError('任务命令授权已失效')
            name = 'outpost-task-' + uuid4().hex
            self._cleanup_pending = name
            try:
                # 等创建请求收尾再处理取消，避免删除先于创建到达 Docker。
                creation = asyncio.create_task(self._docker(
                    'container', 'create', '--pull=never', '--name', name, '--label', 'org.outpost.task-sandbox=1',
                    '--label', self._owner_label,
                    '--runtime=outpost-gvisor', '--network=none', '--cpus=2', '--memory=4g', '--memory-swap=4g',
                    '--pids-limit=128', '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges',
                    '--log-driver=none', '--no-healthcheck', '--user', f'{os.getuid()}:{os.getgid()}',
                    '--workdir=/work', '--tmpfs', '/tmp:rw,noexec,nosuid,nodev,size=64m', *mounts,
                    '--entrypoint=/bin/sleep', self.image, 'infinity', timeout=20))
                try:
                    created = await asyncio.shield(creation)
                except asyncio.CancelledError:
                    await _settle(creation)
                    raise
                except FileNotFoundError as error:
                    self._cleanup_pending = None
                    raise SandboxError('未找到本机 Docker 客户端') from error
                self._require_success(created, '创建')
                self._require_success(await self._docker('container', 'start', name, timeout=20), '启动')
                yield _Phase(self, name, authorize)
            finally:
                if self._cleanup_pending is not None:
                    removal = asyncio.create_task(self._remove(name))
                    try:
                        await asyncio.shield(removal)
                    except asyncio.CancelledError:
                        await _settle(removal)
                        raise

    async def _recover_containers(self):
        previous = await self._docker('container', 'ls', '-aq', '--no-trunc', '--filter',
                                      f'label={self._owner_label}', timeout=20)
        self._require_success(previous, '检查上次遗留的')
        container_ids = previous.output.splitlines()
        if previous.truncated or any(not re.fullmatch(r'[a-f0-9]{64}', value) for value in container_ids):
            raise SandboxError('无法核对同一状态目录遗留的容器')
        for container_id in container_ids:
            await self._remove(container_id)
        self._checked_previous_containers = True

    @staticmethod
    def _require_success(result, action):
        if result.exit_code:
            raise SandboxError(f'{action}任务容器失败：{result.output.strip()}')

    async def _remove(self, name):
        result = await self._docker('container', 'rm', '--force', name, timeout=20)
        if result.exit_code and f'No such container: {name}' not in result.output:
            self._require_success(result, '清理')
        self._cleanup_pending = None


class _Phase:
    def __init__(self, sandbox, name, authorize):
        self._sandbox = sandbox
        self._name = name
        self._authorize = authorize
        self._remaining = 600.0
        self._failed = False
        self._lock = asyncio.Lock()

    async def run(self, argv: Sequence[str], *, timeout: float = 120):
        if (isinstance(argv, (str, bytes)) or not argv
                or any(not isinstance(arg, str) or '\x00' in arg for arg in argv)
                or not argv[0] or argv[0].startswith('-')
                or not 0 < timeout <= 120):
            raise ValueError('任务命令或超时无效')
        async with self._lock:
            if self._failed or self._remaining <= 0 or self._sandbox._cleanup_pending != self._name:
                raise SandboxError('执行阶段已经结束')
            if not self._authorize():
                raise SandboxError('任务命令授权已失效')
            loop = asyncio.get_running_loop()
            started = loop.time()
            try:
                return await self._sandbox._docker('container', 'exec', self._name, *argv,
                                                   timeout=min(timeout, self._remaining))
            except (TimeoutError, asyncio.CancelledError):
                self._failed = True
                # 中断 Docker 客户端后，容器中的命令仍可能运行。
                cleanup = asyncio.create_task(self._sandbox._remove(self._name))
                await _settle(cleanup)
                raise
            finally:
                self._remaining -= loop.time() - started


async def _settle(task):
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    return task.result()
