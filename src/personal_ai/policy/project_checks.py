"""电脑端受信项目的离线检查。命令只用于解析，不交给 shell。"""

from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import re
import shlex
import stat
from typing import Callable

from .permissions import protected_project_path


LEGACY_COMMANDS = {
    'node_check': ['node', '--check'], 'node_test': ['node', '--test'],
    'python_compile': ['python', '-m', 'py_compile'], 'python_unittest': ['python', '-m', 'unittest'],
}
RUNNERS = {name: (('/usr/local/bin/node', *args[1:]) if args[0] == 'node' else
                  ('/opt/venv/bin/python', '-B', '-X', 'pycache_prefix=/tmp/cache', *args[1:]))
           for name, args in LEGACY_COMMANDS.items()}


@dataclass(frozen=True)
class ProjectGrant:
    revision_valid: Callable[[], bool]
    deadline: datetime
    node_image: str
    python_image: str | None

    def active(self):
        return datetime.now(timezone.utc) < self.deadline and self.revision_valid()


@dataclass(frozen=True)
class ProjectCheck:
    """结构化的受信项目检查计划。

    ``inputs`` 是沙箱只读输入，``writes`` 是沙箱工作区内的可写副本；
    两者都绑定到当前项目相对路径，绝不接受 Shell 片段或任意 cwd。
    """

    argv: tuple[str, ...]
    files: tuple[str, ...]
    writable_files: tuple[str, ...] = ()
    python: bool = False
    runner: str = 'node_test'
    entry: str = ''

    @staticmethod
    def _relative_name(value, suffixes):
        if not isinstance(value, str) or not value or len(value) > 239:
            return None
        path = Path(value)
        if (not re.fullmatch(r'[\w][\w. /-]{0,238}', value) or str(path) != value
                or not path.is_relative_to('.') or any(part in {'', '.', '..'} or part.startswith('.') for part in path.parts)
                or protected_project_path(path) or path.suffix not in suffixes):
            return None
        return value

    @classmethod
    def from_plan(cls, arguments):
        if not isinstance(arguments, dict) or arguments.keys() - {'runner', 'entry', 'inputs', 'writes', 'timeout'}:
            return None
        runner = arguments.get('runner')
        timeout = arguments.get('timeout', 30)
        if not isinstance(runner, str) or type(timeout) is not int or not 1 <= timeout <= 120:
            return None
        prefix = RUNNERS.get(runner)
        if not prefix:
            return None
        python = runner.startswith('python_')
        suffixes = {'.py'} if python else {'.js', '.mjs', '.cjs'}
        entry = cls._relative_name(arguments.get('entry'), suffixes)
        inputs, writes = arguments.get('inputs', []), arguments.get('writes', [])
        if (not entry or not isinstance(inputs, list) or not isinstance(writes, list)
                or len(inputs) + len(writes) > 32 or writes and runner not in {'node_test', 'python_unittest'}):
            return None
        if (any(not cls._relative_name(name, suffixes | {'.json', '.txt'}) for name in inputs)
                or any(not cls._relative_name(name, {'.json', '.txt', '.out', '.log'}) for name in writes)
                or len(set(inputs + writes)) != len(inputs) + len(writes)):
            return None
        files = (entry, *(name for name in inputs if name != entry))
        return cls((*prefix, entry), files, tuple(writes), python, runner, entry)

    @classmethod
    def parse(cls, arguments):
        """历史命令只解析为只读计划，禁止把结构化参数混入 bash。"""
        if not isinstance(arguments, dict) or arguments.keys() - {'command', 'cwd', 'timeout'}:
            return None
        command = arguments.get('command')
        if not isinstance(command, str) or len(command) > 4096:
            return None
        try:
            words = shlex.split(command)
        except ValueError:
            return None
        if words and words[0] == 'python3':
            words[0] = 'python'
        for runner, prefix in LEGACY_COMMANDS.items():
            if words[:len(prefix)] != prefix:
                continue
            names = words[len(prefix):]
            if not names or len(names) > 33 or (len(names) > 1 and (names[1] != '--inputs' or len(names) == 2)):
                return None
            if names[0] in names[2:] or any(Path(name).suffix == '.txt' for name in names[2:]):
                return None
            return cls.from_plan({'runner': runner, 'entry': names[0], 'inputs': names[2:]})
        return None

    def matches(self, grant, sandbox):
        if not sandbox or not grant:
            return False
        if self.python:
            return bool(grant.python_image and grant.python_image == sandbox.office_image)
        return grant.node_image == sandbox.image

    @property
    def resources(self):
        return {'read': self.files, 'write': self.writable_files}

    def stage(self, directory, permission, policy, binding, writable_directory=None):
        """逐级固定目录描述符，限制副本大小，避免软链接替换和特殊文件。"""
        from ..runtime.contracts import ToolCall
        root = permission.project_root
        total = 0
        hashes = {}
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        if self.writable_files and writable_directory is None:
            raise ValueError('缺少可写副本目录')
        with ExitStack() as stack:
            parent = os.open(root, flags)
            stack.callback(os.close, parent)
            info = os.fstat(parent)
            if permission.project_identity != f'{info.st_dev}:{info.st_ino}':
                raise ValueError('项目目录已变化')
            entries = [(name, directory) for name in self.files]
            entries.extend((name, writable_directory) for name in self.writable_files)
            for name, target_root in entries:
                path = root / name
                read = ToolCall('project-check', 'read', {'path': str(path)})
                if (not permission.review(read, binding).allowed
                        or not policy.review(read, binding, require_existing_read=True, recheck=True).allowed):
                    raise ValueError('检查输入未经授权')
                with ExitStack() as folders:
                    fd = parent
                    for part in Path(name).parts[:-1]:
                        fd = os.open(part, flags, dir_fd=fd)
                        folders.callback(os.close, fd)
                    source = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                    folders.callback(os.close, source)
                    before = os.fstat(source)
                    total += before.st_size
                    if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                            or before.st_size > 1024 * 1024 or total > 4 * 1024 * 1024):
                        raise ValueError('检查需要普通的小型源码文件')
                    data = os.read(source, before.st_size + 1)
                    if (len(data) != before.st_size or os.fstat(source).st_ctime_ns != before.st_ctime_ns
                            or not os.path.samestat(before, path.stat(follow_symlinks=False))):
                        raise ValueError('读取期间输入已变化')
                target = target_root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                if name in self.writable_files:
                    mount = directory / name
                    mount.parent.mkdir(parents=True, exist_ok=True)
                    mount.touch(exist_ok=False)
                hashes[name] = sha256(data).hexdigest()
        return hashes
