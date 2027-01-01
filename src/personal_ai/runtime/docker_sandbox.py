"""Docker + gVisor 执行阶段。调用方负责命令授权及任务目录的材料交接。"""

import asyncio
from collections.abc import Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
import math
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from uuid import uuid4


# V5 已验证的 linux/amd64 node:20-alpine，禁止按可变标签拉取。
DEFAULT_IMAGE_ID = 'sha256:11cedc39e663e7c5d5cb9cc77a461a0d2adc25537b94e6831a6108f09cb2001b'
IDLE_SECONDS = 60


class SandboxError(RuntimeError):
    pass


@dataclass(frozen=True)
class SandboxResult:
    exit_code: int
    output: str
    truncated: bool


@dataclass
class _Lease:
    status: str = 'warming'
    deadline: float | None = None


class DockerSandbox:
    """容器与执行回合一一对应；仅启动恢复和遗留资源清理需要互斥。"""

    def __init__(self, image: str, *, state: Path, office_image: str | None = None):
        self.office_image = office_image
        self._leases: dict[str, _Lease] = {}
        self._unavailable = False
        self.image = image
        self._owner_label = 'org.outpost.sandbox-owner=' + sha256(os.fsencode(state.resolve())).hexdigest()
        self._checked_previous_containers = False
        self._slots = asyncio.BoundedSemaphore(2)
        self._recovery = asyncio.Lock()
        self._cleanup_pending: set[str] = set()

    @classmethod
    def from_environment(cls, *, state: Path):
        office = os.environ.get('OUTPOST_OFFICE_IMAGE_ID')
        if not office:
            try:
                office = (Path(__file__).resolve().parents[3] / '.image-id').read_text('ascii').strip()
            except (OSError, UnicodeError):
                office = None
        return cls(os.environ.get('OUTPOST_SANDBOX_IMAGE_ID') or DEFAULT_IMAGE_ID, state=state, office_image=office)

    def status(self):
        states = {lease.status for lease in self._leases.values()}
        status = next((s for s in ('running', 'warming', 'warm', 'releasing') if s in states),
                      'unavailable' if self._unavailable or self._cleanup_pending else 'standby')
        deadlines = [lease.deadline for lease in self._leases.values() if lease.deadline is not None]
        remaining = None
        if status == 'warm' and deadlines:
            remaining = max(0, math.ceil(max(deadlines) - asyncio.get_running_loop().time()))
        return {'status': status, 'idle_seconds': IDLE_SECONDS, 'remaining_seconds': remaining}

    @asynccontextmanager
    async def _lease(self, authorize, image):
        async with self._slots:
            if not authorize():
                raise SandboxError('任务命令授权已失效')
            name = 'outpost-task-' + uuid4().hex
            self._leases[name] = _Lease()
            try:
                if not re.fullmatch(r'sha256:[a-f0-9]{64}', image):
                    raise SandboxError('沙箱必须使用固定的本地 Docker 镜像 ID')
                async with self._recovery:
                    if not self._checked_previous_containers:
                        await self._recover_containers()
                    # 已创建但尚未退出的其他回合不属于遗留容器。
                    for orphan in self._cleanup_pending.difference(self._leases):
                        await self._remove(orphan)
                yield name
            except (SandboxError, OSError, TimeoutError):
                self._unavailable = True
                raise
            finally:
                del self._leases[name]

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
    async def phase(self, directory: Path, *, authorize, office=False, project_check=False, writable_files=()):
        """挂载 Runtime 已隔离的 inputs、work、outputs 三个同级目录。"""
        if os.getuid() == 0:
            raise SandboxError('任务沙箱需要以普通系统用户运行 Outpost')
        mounts = []
        directory = Path(directory)
        for name in ('inputs', 'work', 'outputs'):
            path = directory / name
            if project_check and name != 'inputs':
                mounts.extend(('--tmpfs', f'/{name}:rw,noexec,nosuid,nodev,size=32m'))
                continue
            if (not path.is_absolute() or path.resolve(strict=True) != path or not path.is_dir()
                    or any(char in str(path) for char in ',\r\n"')):
                raise SandboxError(f'沙箱目录 {name} 无法安全挂载')
            mode = ',readonly' if name == 'inputs' else ''
            mounts.extend(('--mount', f'type=bind,source={path},target=/{name}{mode}'))
        # 只把已核对的临时普通文件叠挂到只读输入树，绝不挂载项目原件或可写目录。
        if writable_files:
            mounts.extend(('--ulimit', 'fsize=1048576:1048576'))
        for relative in writable_files:
            source = directory / 'work' / relative
            if (not project_check or Path(relative).is_absolute() or '..' in Path(relative).parts
                    or not re.fullmatch(r'[\w][\w. /-]{0,238}', relative)
                    or source.resolve(strict=True) != source or not source.is_file() or source.stat().st_nlink != 1):
                raise SandboxError('沙箱可写副本无效')
            mounts.extend(('--mount', f'type=bind,source={source},target=/inputs/{relative}'))
        image = self.office_image if office else self.image
        if not image:
            raise SandboxError('未配置办公镜像，请先运行 docker-deploy.sh')
        async with self._lease(authorize, image) as name:
            if not authorize():
                raise SandboxError('任务命令授权已失效')
            self._cleanup_pending.add(name)
            try:
                # 等创建请求收尾再处理取消，避免删除先于创建到达 Docker。
                creation = asyncio.create_task(self._docker(
                    'container', 'create', '--pull=never', '--name', name, '--label', 'org.outpost.task-sandbox=1',
                    '--label', self._owner_label,
                    '--runtime=outpost-gvisor', '--network=none', '--cpus=2', '--memory=4g', '--memory-swap=4g',
                    '--pids-limit=128', '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges',
                    '--log-driver=none', '--no-healthcheck', '--user', f'{os.getuid()}:{os.getgid()}',
                    '--workdir=/inputs' if project_check else '--workdir=/work', '--tmpfs', '/tmp:rw,noexec,nosuid,nodev,size=64m', *mounts,
                    '--entrypoint=/bin/sleep', image, 'infinity', timeout=20))
                try:
                    created = await asyncio.shield(creation)
                except asyncio.CancelledError:
                    await _settle(creation)
                    raise
                except FileNotFoundError as error:
                    self._cleanup_pending.discard(name)
                    raise SandboxError('未找到本机 Docker 客户端') from error
                self._require_success(created, '创建')
                self._require_success(await self._docker('container', 'start', name, timeout=20), '启动')
                self._leases[name].status = 'warm'
                self._unavailable = False
                yield _Phase(self, name, authorize)
            finally:
                if name in self._cleanup_pending:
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
        if name in self._leases:
            self._leases[name].status = 'releasing'
        result = await self._docker('container', 'rm', '--force', name, timeout=20)
        if result.exit_code and f'No such container: {name}' not in result.output:
            self._require_success(result, '清理')
        self._cleanup_pending.discard(name)


class _Phase:
    def __init__(self, sandbox, name, authorize):
        self._sandbox = sandbox
        self._name = name
        self._authorize = authorize
        self._remaining = 600.0
        self._failed = False
        self._lock = asyncio.Lock()

    def set_idle_deadline(self, deadline):
        self._sandbox._leases[self._name].deadline = deadline

    async def run(self, argv: Sequence[str], *, timeout: float = 120, authorize=None, on_started=None):
        if (isinstance(argv, (str, bytes)) or not argv
                or any(not isinstance(arg, str) or '\x00' in arg for arg in argv)
                or not argv[0] or argv[0].startswith('-')
                or not 0 < timeout <= 120):
            raise ValueError('任务命令或超时无效')
        async with self._lock:
            if self._failed or self._remaining <= 0 or self._name not in self._sandbox._leases or self._name not in self._sandbox._cleanup_pending:
                raise SandboxError('执行阶段已经结束')
            if not (authorize or self._authorize)():
                raise SandboxError('任务命令授权已失效')
            loop = asyncio.get_running_loop()
            started = loop.time()
            lease = self._sandbox._leases[self._name]
            lease.status = 'running'
            lease.deadline = None
            if on_started is not None:
                on_started()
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
                if lease.status == 'running':
                    lease.status = 'warm'


class DockerSandboxTurn:
    """同一轮的获准命令共用目录和可用容器。空闲时归还沙箱名额。"""

    idle_seconds = IDLE_SECONDS

    def __init__(self, sandbox: DockerSandbox, state: Path, *, office_inputs=None):
        self.office_inputs = office_inputs
        self._sandbox = sandbox
        self._state = state
        self._files = None
        self._phase = None
        self._resources = AsyncExitStack()
        self._idle = None
        self._lock = asyncio.Lock()
        self._remaining = 600.0
        self._closed = False
        self._failed = False

    async def run(self, argv, *, timeout, authorize, on_started, collect=None):
        async with self._lock:
            if self._closed or self._failed or self._remaining <= 0:
                raise SandboxError('沙箱执行阶段已结束')
            if self._idle is not None:
                self._idle.cancel()
                self._idle = None
            try:
                if not authorize():
                    raise SandboxError('任务命令授权已失效')
                if self._files is None:
                    self._files = TemporaryDirectory(prefix='sandbox-', dir=self._state)
                    for name in ('inputs', 'work', 'outputs'):
                        (Path(self._files.name) / name).mkdir()
                    if self.office_inputs is not None:
                        self.office_inputs.stage(Path(self._files.name) / 'inputs')
                if self._phase is None:
                    self._phase = await self._resources.enter_async_context(
                        self._sandbox.phase(Path(self._files.name), authorize=authorize,
                                            office=self.office_inputs is not None),
                    )
                loop = asyncio.get_running_loop()
                started = loop.time()
                try:
                    result = await self._phase.run(argv, timeout=min(timeout, self._remaining),
                                                   authorize=authorize, on_started=on_started)
                    if collect is not None and result.exit_code == 0:
                        if not authorize():
                            raise SandboxError('交付前授权已失效')
                        collect(Path(self._files.name) / 'outputs')
                finally:
                    self._remaining -= loop.time() - started
            except (TimeoutError, asyncio.CancelledError, SandboxError, OSError, ValueError):
                self._failed = True
                await self._release()
                raise
            self._phase.set_idle_deadline(loop.time() + self.idle_seconds)
            self._idle = asyncio.create_task(self._release_when_idle())
            return result

    async def _release_when_idle(self):
        await asyncio.sleep(self.idle_seconds)
        async with self._lock:
            self._idle = None
            try:
                await self._release()
            except (SandboxError, OSError, TimeoutError):
                # DockerSandbox retains ownership of a failed removal for retry.
                self._failed = True

    async def use_office(self, inputs):
        # 首条命令可能只是 pwd。切换镜像时保留本轮已消耗的执行时间。
        async with self._lock:
            if self.office_inputs is None:
                await self._release()
                if self._files is not None:
                    self._files.cleanup()
                    self._files = None
                self.office_inputs = inputs

    async def suspend(self):
        async with self._lock:
            await self._release()

    async def _release(self):
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None
        self._phase = None
        await self._resources.aclose()

    async def close(self):
        async with self._lock:
            self._closed = True
            try:
                await self._release()
            finally:
                if self._files is not None:
                    self._files.cleanup()
                    self._files = None


async def _settle(task):
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    return task.result()
