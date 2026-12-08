"""保存脚本实际可见的运行时副本；不授予挂载或执行权限。"""

from dataclasses import dataclass
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import stat
from tempfile import TemporaryDirectory


class ScriptEnvironmentError(ValueError):
    pass


class ScriptEnvironmentCancelled(ScriptEnvironmentError):
    pass


def _check_cancelled(cancelled):
    if cancelled is not None and cancelled.is_set():
        raise ScriptEnvironmentCancelled('运行环境准备已取消')


def _copy_file(source, destination, cancelled):
    _check_cancelled(cancelled)
    try:
        incoming = open(source, 'rb')
    except PermissionError:
        if os.access(source, os.X_OK, effective_ids=True):
            raise ScriptEnvironmentError('运行环境包含可执行但不可读取的文件，不能用占位替代')
        info = os.stat(source)
        Path(destination).touch()
        os.chmod(destination, 0)
        os.utime(destination, ns=(info.st_atime_ns, info.st_mtime_ns))
        return destination
    with incoming, open(destination, 'wb') as outgoing:
        while chunk := incoming.read(1024 * 1024):
            _check_cancelled(cancelled)
            outgoing.write(chunk)
    shutil.copystat(source, destination)
    return destination


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _tree(root, *, contents=True, cancelled=None, inaccessible=None):
    entries, stamps = [], {}
    pending = [root]
    while pending:
        _check_cancelled(cancelled)
        path = pending.pop()
        info = path.lstat()
        name = path.relative_to(root).as_posix()
        stamps[name] = _stamp(info)
        entry = {'path': name, 'mode': stat.S_IMODE(info.st_mode), 'mtime_ns': info.st_mtime_ns}
        if stat.S_ISLNK(info.st_mode):
            entry.update(kind='link', target=os.readlink(path))
        elif stat.S_ISDIR(info.st_mode):
            entry['kind'] = 'directory'
            pending.extend(sorted(path.iterdir(), reverse=True))
        elif stat.S_ISREG(info.st_mode):
            entry.update(kind='file', size=info.st_size)
            if contents:
                digest = sha256()
                try:
                    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                except PermissionError:
                    if os.access(path, os.X_OK, effective_ids=True):
                        raise ScriptEnvironmentError('运行环境包含可执行但不可读取的文件，不能用占位替代')
                    if inaccessible is not None:
                        inaccessible[name] = {'mode': entry['mode'], 'size': info.st_size,
                                              'uid': info.st_uid, 'gid': info.st_gid,
                                              'mtime_ns': info.st_mtime_ns, 'ctime_ns': info.st_ctime_ns}
                    elif entry['mode'] != 0 or info.st_size != 0:
                        raise ScriptEnvironmentError('冻结环境的不可访问占位文件已变化')
                    entry.update(mode=0, size=0, sha256=digest.hexdigest())
                else:
                    with os.fdopen(descriptor, 'rb') as stream:
                        if _stamp(os.fstat(stream.fileno())) != stamps[name]:
                            raise ScriptEnvironmentError('运行环境文件在读取前变化')
                        while chunk := stream.read(1024 * 1024):
                            _check_cancelled(cancelled)
                            digest.update(chunk)
                        if _stamp(os.fstat(stream.fileno())) != stamps[name]:
                            raise ScriptEnvironmentError('运行环境文件在读取期间变化')
                    entry['sha256'] = digest.hexdigest()
        else:
            raise ScriptEnvironmentError('运行环境包含不能冻结的特殊文件')
        entries.append(entry)
    return entries, stamps


@dataclass(frozen=True)
class FrozenScriptEnvironment:
    digest: str
    root: Path
    targets: tuple[str, ...]

    def mounts(self):
        return {Path(target): self.root / 'mounts' / str(index)
                for index, target in enumerate(self.targets)}


class ScriptEnvironmentCache:
    """一个状态目录共享完整对象；捕获成本由调用方在任务准备阶段承担。"""

    def __init__(self, root: Path):
        self.root = root.resolve()

    def load(self, digest: str, *, cancelled=None):
        if len(digest) != 64 or any(char not in '0123456789abcdef' for char in digest):
            raise ScriptEnvironmentError('运行环境身份格式无效')
        root = self.root / digest
        try:
            if root.is_symlink() or (root / 'mounts').is_symlink():
                raise ScriptEnvironmentError('冻结运行环境目录不能是符号链接')
            manifest = json.loads((root / 'manifest.json').read_bytes())
            if sha256(_json(manifest)).hexdigest() != digest or manifest.get('schema') != 1:
                raise ScriptEnvironmentError('运行环境清单与冻结身份不一致')
            targets, verified = [], []
            for index, mount in enumerate(manifest['mounts']):
                target = Path(mount['target'])
                if not target.is_absolute() or '..' in target.parts or str(target) in targets:
                    raise ScriptEnvironmentError('运行环境挂载目标无效')
                source = root / 'mounts' / str(index)
                entries, stamps = _tree(source, cancelled=cancelled)
                if entries != mount['entries']:
                    raise ScriptEnvironmentError('冻结运行环境的文件内容或属性已变化')
                verified.append((source, stamps))
                targets.append(str(target))
            for source, stamps in verified:
                if _tree(source, contents=False, cancelled=cancelled)[1] != stamps:
                    raise ScriptEnvironmentError('冻结运行环境在核验期间变化')
            return FrozenScriptEnvironment(digest, root, tuple(targets))
        except (OSError, KeyError, TypeError, json.JSONDecodeError) as error:
            raise ScriptEnvironmentError('冻结运行环境缺失或无法读取') from error

    def capture(self, mounts: dict[Path, Path], *, cancelled=None):
        """target → 宿主source；只接收Harness选定的挂载，不接受模型配置。"""
        if not mounts or any(not target.is_absolute() or '..' in target.parts for target in mounts):
            raise ScriptEnvironmentError('运行环境须包含规范的绝对挂载目标')
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            with (self.root / '.capture.lock').open('a') as lock:
                if cancelled is None:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                else:
                    while True:
                        _check_cancelled(cancelled)
                        try:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            cancelled.wait(0.05)
                sources = [(target, source.resolve(strict=True)) for target, source in sorted(mounts.items())]
                manifest, stamps = {'schema': 1, 'mounts': []}, []
                for target, source in sources:
                    inaccessible = {}
                    entries, observed = _tree(source, cancelled=cancelled, inaccessible=inaccessible)
                    mount = {'target': str(target), 'entries': entries}
                    if inaccessible:
                        mount['inaccessible_sources'] = inaccessible
                    manifest['mounts'].append(mount)
                    stamps.append(observed)
                digest = sha256(_json(manifest)).hexdigest()
                destination = self.root / digest
                if destination.exists():
                    frozen = self.load(digest, cancelled=cancelled)
                else:
                    with TemporaryDirectory(prefix='.capture-', dir=self.root) as temporary:
                        staging = Path(temporary)
                        (staging / 'mounts').mkdir()
                        for index, (_, source) in enumerate(sources):
                            copied = staging / 'mounts' / str(index)
                            if source.is_dir():
                                shutil.copytree(source, copied, symlinks=True,
                                                copy_function=lambda src, dst: _copy_file(src, dst, cancelled))
                            else:
                                _copy_file(source, copied, cancelled)
                            if _tree(copied, cancelled=cancelled)[0] != manifest['mounts'][index]['entries']:
                                raise ScriptEnvironmentError('运行环境复制结果与原始内容不一致')
                        self._check_sources(sources, stamps, cancelled)
                        (staging / 'manifest.json').write_bytes(_json(manifest))
                        staging.rename(destination)
                    frozen = FrozenScriptEnvironment(digest, destination,
                                                     tuple(str(target) for target, _ in sources))
                self._check_sources(sources, stamps, cancelled)
                return frozen
        except OSError as error:
            raise ScriptEnvironmentError('运行环境捕获失败，未取得可用冻结对象') from error

    @staticmethod
    def _check_sources(sources, stamps, cancelled=None):
        for (_, source), expected in zip(sources, stamps):
            if _tree(source, contents=False, cancelled=cancelled)[1] != expected:
                raise ScriptEnvironmentError('运行环境在捕获期间变化，请重新准备任务')
