"""验证已保存的工作目录快照，只恢复到回放新建的独占目录。"""

from hashlib import sha256
from io import BytesIO
from pathlib import Path, PurePosixPath
from shutil import rmtree
from stat import S_IFMT, S_IFDIR, S_IFREG
from zipfile import BadZipFile, ZIP_STORED, ZipFile



def script_workspace_members(snapshot):
    # artifacts 的公开导出依赖评测模块，延迟导入以保持共享限制且避免循环初始化。
    from ..artifacts.script_outputs import (
        SCRIPT_OUTPUT_BYTES, SCRIPT_OUTPUT_DEPTH, SCRIPT_OUTPUT_ENTRIES, SCRIPT_OUTPUT_FILES,
    )
    if not isinstance(snapshot, dict) or not {'failure', 'manifest', 'sha256', 'content'} <= snapshot.keys():
        raise ValueError('初始工作目录快照缺少完整记录')
    if snapshot['failure'] is not None:
        raise ValueError('初始工作目录快照不可用')
    raw, manifest = snapshot['content'], snapshot['manifest']
    members = []
    if raw is None:
        if manifest != [] or snapshot['sha256'] is not None:
            raise ValueError('空工作目录证据不一致')
    else:
        if (not isinstance(raw, bytes) or len(raw) > SCRIPT_OUTPUT_BYTES + 2 * 1024 * 1024
                or sha256(raw).hexdigest() != snapshot['sha256']):
            raise ValueError('初始工作目录归档摘要或大小不符')
        try:
            with ZipFile(BytesIO(raw)) as archive:
                entries = archive.infolist()
                if len(entries) > SCRIPT_OUTPUT_ENTRIES:
                    raise ValueError('初始工作目录条目数超限')
                seen, files, actual = set(), set(), []
                total = 0
                for entry in entries:
                    directory = entry.is_dir()
                    name = entry.filename[:-1] if directory else entry.filename
                    path = PurePosixPath(name)
                    if (not path.parts or path.is_absolute() or '..' in path.parts or str(path) != name
                            or len(path.parts) > SCRIPT_OUTPUT_DEPTH + 1 or name in seen
                            or '\\' in name or ':' in name or any(ord(c) < 32 for c in name)):
                        raise ValueError('初始工作目录包含非法或重复路径')
                    seen.add(name)
                    expected_type = S_IFDIR if directory else S_IFREG
                    if (entry.compress_type != ZIP_STORED or entry.flag_bits & 1
                            or S_IFMT(entry.external_attr >> 16) != expected_type):
                        raise ValueError('初始工作目录含不支持的文件类型或压缩格式')
                    if directory and entry.file_size != 0:
                        raise ValueError('目录成员不能携带文件内容')
                    if not directory:
                        files.add(name)
                    if len(files) > SCRIPT_OUTPUT_FILES or entry.file_size > SCRIPT_OUTPUT_BYTES - total:
                        raise ValueError('初始工作目录文件数或字节超限')
                    with archive.open(entry) as stream:
                        content = stream.read(SCRIPT_OUTPUT_BYTES - total + 1)
                    total += len(content)
                    if total > SCRIPT_OUTPUT_BYTES or len(content) != entry.file_size:
                        raise ValueError('初始工作目录成员大小不符')
                    item = {'path': entry.filename, 'bytes': len(content), 'sha256': sha256(content).hexdigest()}
                    if directory:
                        item['directory'] = True
                    actual.append(item)
                    members.append((path, directory, content))
                if any(str(parent) in files for path, _, _ in members for parent in path.parents):
                    raise ValueError('初始工作目录存在文件与目录路径冲突')
                if actual != manifest:
                    raise ValueError('初始工作目录清单或成员摘要不符')
        except (BadZipFile, RuntimeError, NotImplementedError) as error:
            raise ValueError('初始工作目录归档不可读') from error
    return members


def restore_script_workspace(snapshot, destination: Path):
    members = script_workspace_members(snapshot)
    # 父目录由回放器建立；已有目标一律拒绝，不能覆盖另一个任务的文件。
    if not destination.is_absolute() or destination.parent.resolve(strict=True) != destination.parent:
        raise ValueError('恢复目标不是独立的规范目录')
    destination.mkdir(mode=0o700)
    try:
        for path, directory, content in members:
            target = destination.joinpath(*path.parts)
            if directory:
                target.mkdir(mode=0o700, parents=True, exist_ok=True)
            else:
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with target.open('xb') as stream:
                    stream.write(content)
    except OSError:
        rmtree(destination)
        raise
