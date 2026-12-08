"""记录脚本获准挂载文件的执行前字节，不遍历额外材料目录。"""

from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
from stat import S_ISREG
from zipfile import ZipFile, ZipInfo

from .script_outputs import SCRIPT_OUTPUT_BYTES, SCRIPT_OUTPUT_FILES


def capture_script_inputs(paths):
    paths = sorted(paths)
    if len(paths) > SCRIPT_OUTPUT_FILES:
        return None, [], 'script_input_file_limit'
    manifest, total = [], 0
    archive = BytesIO()
    try:
        with ZipFile(archive, 'w') as bundle:
            for index, source in enumerate(paths):
                path = Path(source)
                if not path.is_absolute() or '..' in path.parts or path.name in {'', '.', '..'}:
                    return None, [], 'script_input_invalid_path'
                directory = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    for component in path.parts[1:-1]:
                        child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                        os.close(directory)
                        directory = child
                    descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                    with os.fdopen(descriptor, 'rb') as stream:
                        before = os.fstat(stream.fileno())
                        if not S_ISREG(before.st_mode):
                            return None, [], 'script_input_not_regular'
                        if before.st_size > SCRIPT_OUTPUT_BYTES - total:
                            return None, [], 'script_input_byte_limit'
                        raw = stream.read(SCRIPT_OUTPUT_BYTES - total + 1)
                        after = os.fstat(stream.fileno())
                    if len(raw) > SCRIPT_OUTPUT_BYTES - total:
                        return None, [], 'script_input_byte_limit'
                    current = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                    identity = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)
                    if identity(before) != identity(after) or identity(after) != identity(current) or len(raw) != after.st_size:
                        return None, [], 'script_input_changed_during_capture'
                finally:
                    os.close(directory)
                total += len(raw)
                entry = f'input-{index + 1:04d}'
                info = ZipInfo(entry)
                info.external_attr = 0o100600 << 16
                bundle.writestr(info, raw)
                manifest.append({'path': str(path), 'entry': entry, 'bytes': len(raw), 'sha256': sha256(raw).hexdigest()})
        return archive.getvalue(), manifest, None
    except OSError:
        return None, [], 'script_input_unreadable'
