"""冻结脚本交付目录；不解释脚本输出中的路径、不执行文件。"""

from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from .delivery_validation import content_issue


SCRIPT_OUTPUT_BYTES = 32 * 1024 * 1024
SCRIPT_OUTPUT_FILES = 256
SCRIPT_OUTPUT_ENTRIES = 1024
SCRIPT_OUTPUT_DEPTH = 32


def capture_script_outputs(directory: Path, *, include_directories=False, validate_delivery=False):
    """返回ZIP字节、逐文件清单、失败原因；空目录不生成产物。"""
    if not directory.is_absolute() or '..' in directory.parts:
        return None, [], 'script_output_invalid_path'
    descriptor = None
    manifest = []
    total = entries = file_count = 0
    archive = BytesIO()

    def collect(folder, prefix, depth, bundle):
        nonlocal total, entries, file_count
        if depth > SCRIPT_OUTPUT_DEPTH:
            raise ValueError('script_output_depth_limit')
        with os.scandir(folder) as listing:
            names = []
            for entry in listing:
                entries += 1
                if entries > SCRIPT_OUTPUT_ENTRIES:
                    raise ValueError('script_output_entry_limit')
                names.append(entry.name)
        for name in sorted(names):
            # ZIP使用正斜杠；拒绝在其他平台解压后会改变路径含义的名称。
            if '\\' in name or ':' in name or any(ord(char) < 32 for char in name):
                raise ValueError('script_output_invalid_name')
            path = f'{prefix}/{name}' if prefix else name
            metadata = os.stat(name, dir_fd=folder, follow_symlinks=False)
            if S_ISDIR(metadata.st_mode):
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
                try:
                    if include_directories:
                        info = ZipInfo(path + '/')
                        info.external_attr = (0o40700 << 16) | 0x10
                        bundle.writestr(info, b'')
                        manifest.append({'path': path + '/', 'directory': True, 'bytes': 0,
                                         'sha256': sha256(b'').hexdigest()})
                    collect(child, path, depth + 1, bundle)
                finally:
                    os.close(child)
                continue
            if not S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise ValueError('script_output_not_regular')
            if file_count >= SCRIPT_OUTPUT_FILES:
                raise ValueError('script_output_file_limit')
            child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            with os.fdopen(child, 'rb') as stream:
                before = os.fstat(stream.fileno())
                if not S_ISREG(before.st_mode) or before.st_nlink != 1:
                    raise ValueError('script_output_not_regular')
                if before.st_size > SCRIPT_OUTPUT_BYTES - total:
                    raise ValueError('script_output_byte_limit')
                raw = stream.read(SCRIPT_OUTPUT_BYTES - total + 1)
                after = os.fstat(stream.fileno())
            if len(raw) > SCRIPT_OUTPUT_BYTES - total:
                raise ValueError('script_output_byte_limit')
            if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                    after.st_size, after.st_mtime_ns, after.st_ctime_ns) or len(raw) != after.st_size:
                raise ValueError('script_output_changed_during_capture')
            total += len(raw)
            file_count += 1
            info = ZipInfo(path)
            info.compress_type = ZIP_STORED
            info.external_attr = 0o100600 << 16
            bundle.writestr(info, raw)
            entry = {'path': path, 'bytes': len(raw), 'sha256': sha256(raw).hexdigest()}
            if validate_delivery and (issue := content_issue(path, raw)):
                entry['content_issue'] = issue
            manifest.append(entry)

    try:
        descriptor = os.open(directory.anchor, os.O_RDONLY | os.O_DIRECTORY)
        for component in directory.parts[1:]:
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        with ZipFile(archive, 'w') as bundle:
            collect(descriptor, '', 0, bundle)
        return (archive.getvalue() if manifest else None), manifest, None
    except ValueError as error:
        return None, [], str(error)
    except OSError:
        return None, [], 'script_output_unreadable'
    finally:
        if descriptor is not None:
            os.close(descriptor)
