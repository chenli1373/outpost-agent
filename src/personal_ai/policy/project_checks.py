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
    argv: tuple[str, ...]
    files: tuple[str, ...]
    python: bool

    @classmethod
    def parse(cls, arguments):
        command = arguments.get('command')
        if not isinstance(command, str) or len(command) > 4096:
            return None
        try:
            words = shlex.split(command)
        except ValueError:
            return None
        if words[:2] in (['node', '--check'], ['node', '--test']):
            prefix = ('/usr/local/bin/node', words[1])
            names, python = words[2:], False
        elif words[:3] in (['python', '-m', 'unittest'], ['python3', '-m', 'unittest'],
                            ['python', '-m', 'py_compile'], ['python3', '-m', 'py_compile']):
            prefix = ('/opt/venv/bin/python', '-B', '-X', 'pycache_prefix=/tmp/cache', '-m', words[2])
            names, python = words[3:], True
        else:
            return None
        if not names or len(names) > 33 or (len(names) > 1 and (names[1] != '--inputs' or len(names) == 2)):
            return None
        files = (names[0], *names[2:])
        suffixes = {'.py'} if python else {'.js', '.mjs', '.cjs'}
        if Path(files[0]).suffix not in suffixes or len(set(files)) != len(files):
            return None
        for name in files:
            path = Path(name)
            if (not re.fullmatch(r'[\w][\w. /-]{0,239}', name) or str(path) != name
                    or any(part.startswith('.') for part in path.parts) or protected_project_path(path)
                    or path.suffix not in suffixes | {'.json'}):
                return None
        return cls((*prefix, files[0]), files, python)

    def matches(self, grant, sandbox):
        if not sandbox or not grant:
            return False
        if self.python:
            return bool(grant.python_image and grant.python_image == sandbox.office_image)
        return grant.node_image == sandbox.image

    def stage(self, directory, permission, policy, binding):
        """逐级固定目录描述符，限制副本大小，避免软链接替换和特殊文件。"""
        from ..runtime.contracts import ToolCall
        root = permission.project_root
        total = 0
        hashes = {}
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        with ExitStack() as stack:
            parent = os.open(root, flags)
            stack.callback(os.close, parent)
            info = os.fstat(parent)
            if permission.project_identity != f'{info.st_dev}:{info.st_ino}':
                raise ValueError('项目目录已变化')
            for name in self.files:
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
                target = directory / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                hashes[name] = sha256(data).hexdigest()
        return hashes
