"""按已授权工具路径核对读写结果的原始字节。"""

from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
from stat import S_ISREG


FILE_EVIDENCE_LIMIT = 256 * 1024


def frozen_new_write_status(path, content, digest, preview, *, edit_before=None):
    """Classify frozen write evidence without consulting the live filesystem."""
    try:
        preview = json.loads(preview) if preview is not None else None
    except json.JSONDecodeError:
        return 'preview_invalid'
    if not isinstance(path, str) or not isinstance(preview, dict) or preview.get('path') != path:
        return 'path_mismatch'
    parsed = PurePosixPath(path)
    if not parsed.is_absolute() or '..' in parsed.parts or str(parsed) != path or not parsed.name:
        return 'path_mismatch'
    if 'before_sha256' not in preview:
        return 'initial_state_missing'
    before_digest = preview['before_sha256']
    if before_digest is not None and edit_before is None:
        return 'overwrite'
    if edit_before is not None and (not isinstance(edit_before, bytes) or len(edit_before) > FILE_EVIDENCE_LIMIT
                                    or sha256(edit_before).hexdigest() != before_digest):
        return 'snapshot_mismatch'
    if (not isinstance(content, bytes) or len(content) > FILE_EVIDENCE_LIMIT
            or preview.get('after_sha256') != digest or sha256(content).hexdigest() != digest):
        return 'snapshot_mismatch'
    try:
        content.decode('utf-8')
        if edit_before is not None:
            edit_before.decode('utf-8')
    except UnicodeError:
        return 'snapshot_not_text'
    if b'\0' in content or (edit_before is not None and b'\0' in edit_before):
        return 'snapshot_not_text'
    return 'edit' if edit_before is not None else 'new_file'


def capture_verified_file(preview):
    """返回本次读到且匹配预期的原始字节；失败时不返回正文。"""
    if not isinstance(preview['after_sha256'], str):
        return None, 'file_evidence_hash_mismatch'
    return read_evidence_file(Path(preview['path']), expected=preview['after_sha256'])


def read_evidence_file(path, *, expected=None):
    """调用方先核对授权。逐级拒绝符号链接，只读有大小上限的文本。"""
    if not path.is_absolute() or '..' in path.parts:
        return None, 'file_evidence_invalid_path'
    descriptor = None
    file_descriptor = None
    try:
        descriptor = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
        for component in path.parts[1:-1]:
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        file_descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
        if not S_ISREG(os.fstat(file_descriptor).st_mode):
            return None, 'file_evidence_not_regular'
        with os.fdopen(file_descriptor, 'rb') as stream:
            file_descriptor = None  # 文件描述符由 stream 接管。
            content = stream.read(FILE_EVIDENCE_LIMIT + 1)
        if len(content) > FILE_EVIDENCE_LIMIT:
            return None, 'file_evidence_limit'
        if expected is not None and sha256(content).hexdigest() != expected:
            return None, 'file_evidence_hash_mismatch'
        if b'\0' in content:
            return None, 'file_evidence_not_text'
        content.decode('utf-8')
        return content, None
    except UnicodeError:
        return None, 'file_evidence_not_text'
    except OSError:
        return None, 'file_evidence_unreadable'
    finally:
        if file_descriptor is not None:
            os.close(file_descriptor)
        if descriptor is not None:
            os.close(descriptor)
