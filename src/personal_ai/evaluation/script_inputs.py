"""校验原调用输入快照，只返回隔离回放使用的字节和显式路径映射。"""

from hashlib import sha256
from io import BytesIO
from pathlib import PurePosixPath
from stat import S_IFMT, S_IFREG
from zipfile import BadZipFile, ZIP_STORED, ZipFile


def frozen_script_inputs(snapshot, paths):
    from ..artifacts.script_outputs import SCRIPT_OUTPUT_BYTES, SCRIPT_OUTPUT_FILES

    if (not isinstance(snapshot, dict) or not {'content', 'sha256', 'manifest', 'failure'} <= snapshot.keys()
            or snapshot['failure'] is not None or not isinstance(snapshot['content'], bytes)
            or not isinstance(snapshot['manifest'], list) or not isinstance(paths, dict)):
        raise ValueError('脚本输入快照缺失或捕获失败')
    raw, manifest = snapshot['content'], snapshot['manifest']
    if len(raw) > SCRIPT_OUTPUT_BYTES + SCRIPT_OUTPUT_FILES * 1024 or sha256(raw).hexdigest() != snapshot['sha256']:
        raise ValueError('脚本输入快照摘要不符或归档过大')
    if len(manifest) > SCRIPT_OUTPUT_FILES:
        raise ValueError('脚本输入文件数超限')
    originals, entries, targets = set(), [], set()
    for item in manifest:
        if (not isinstance(item, dict) or set(item) != {'path', 'entry', 'bytes', 'sha256', 'mount_source'}
                or item['mount_source'] != 'snapshot' or not isinstance(item['path'], str)
                or type(item['bytes']) is not int or not 0 <= item['bytes'] <= SCRIPT_OUTPUT_BYTES):
            raise ValueError('脚本输入未按冻结副本执行或清单格式错误')
        original = PurePosixPath(item['path'])
        if (not original.is_absolute() or '..' in original.parts or str(original) != item['path']
                or item['path'] in originals or item['entry'] != f'input-{len(entries) + 1:04d}'):
            raise ValueError('脚本输入原路径或归档成员非法')
        target = paths.get(item['path'])
        if not isinstance(target, str):
            raise ValueError('脚本输入缺少完整路径映射')
        path = PurePosixPath(target)
        if (not path.parts or path.is_absolute() or str(path) != target or '..' in path.parts
                or path.parts[0] in {'.skill', '.skill-work'} or '\\' in target or ':' in target
                or any(ord(c) < 32 for c in target) or target in targets):
            raise ValueError('脚本输入映射不是独立的规范相对路径')
        originals.add(item['path'])
        entries.append(item['entry'])
        targets.add(target)
    if set(paths) != originals or any(str(parent) in targets for name in targets for parent in PurePosixPath(name).parents):
        raise ValueError('脚本输入映射集合不符或路径冲突')
    result, total = {}, 0
    try:
        with ZipFile(BytesIO(raw)) as archive:
            if archive.namelist() != entries:
                raise ValueError('脚本输入归档成员不匹配')
            for item, member in zip(manifest, archive.infolist()):
                if (member.compress_type != ZIP_STORED or member.flag_bits & 1
                        or S_IFMT(member.external_attr >> 16) != S_IFREG or member.file_size != item['bytes']
                        or member.file_size > SCRIPT_OUTPUT_BYTES - total):
                    raise ValueError('脚本输入归档类型或大小不符')
                content = archive.read(member)
                total += len(content)
                if len(content) != item['bytes'] or sha256(content).hexdigest() != item['sha256']:
                    raise ValueError('脚本输入成员摘要不符')
                result[paths[item['path']]] = content
    except (BadZipFile, RuntimeError, NotImplementedError) as error:
        raise ValueError('脚本输入归档不可读') from error
    return result
