"""读取待导入的 Skill 包；不安装、改写、执行或授予权限。"""

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
from stat import S_ISDIR, S_ISREG

from .loader import SkillFormatError, parse


# 安装原样保存包，不执行脚本；RSI 文本候选仍沿用独立的小额度。
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_PACKAGE_BYTES = 64 * 1024 * 1024
MAX_ENTRIES = 2048


@dataclass(frozen=True)
class PackageFile:
    path: str
    content: bytes

    @property
    def digest(self):
        return sha256(self.content).hexdigest()


@dataclass(frozen=True)
class SkillPackage:
    files: tuple[PackageFile, ...]

    @property
    def digest(self):
        manifest = [(item.path, item.digest) for item in self.files]
        return sha256(json.dumps(manifest, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()

    @property
    def document(self):
        return parse(next(item.content for item in self.files if item.path == 'SKILL.md').decode('utf-8'))


def read_package(directory: Path) -> SkillPackage:
    """冻结原始字节；调用方负责来源授权，身份与来源不从包内声明取得。"""
    if '\0' in os.fspath(directory):
        raise SkillFormatError('Skill 目录路径不能包含空字符')
    files = []
    entries = total = 0

    def visit(descriptor, prefix=''):
        nonlocal entries, total
        for name in sorted(os.listdir(descriptor)):
            entries += 1
            if entries > MAX_ENTRIES:
                raise SkillFormatError('Skill 包目录项超过限制')
            relative = f'{prefix}{name}'
            info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            if S_ISDIR(info.st_mode):
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
                try:
                    visit(child, relative + '/')
                finally:
                    os.close(child)
                continue
            if not S_ISREG(info.st_mode):
                raise SkillFormatError(f'Skill 包只接受普通文件和目录：{relative}')
            child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
            try:
                opened = os.fstat(child)
                if not S_ISREG(opened.st_mode):
                    raise SkillFormatError(f'Skill 包文件类型已变化：{relative}')
                if opened.st_size > MAX_FILE_BYTES:
                    raise SkillFormatError(f'Skill 文件超过大小限制：{relative}')
                with os.fdopen(child, 'rb', closefd=False) as stream:
                    content = stream.read(MAX_FILE_BYTES + 1)
                if len(content) > MAX_FILE_BYTES:
                    raise SkillFormatError(f'Skill 文件超过大小限制：{relative}')
            finally:
                os.close(child)
            total += len(content)
            if total > MAX_PACKAGE_BYTES:
                raise SkillFormatError('Skill 包超过总大小限制')
            files.append(PackageFile(relative, content))

    try:
        root = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            visit(root)
        finally:
            os.close(root)
    except OSError as error:
        raise SkillFormatError('无法读取 Skill 包，目录或文件不可访问或已变化') from error
    package = SkillPackage(tuple(sorted(files, key=lambda item: item.path)))
    if not any(item.path == 'SKILL.md' for item in package.files):
        raise SkillFormatError('Skill 包根目录缺少 SKILL.md')
    try:
        document = package.document
    except UnicodeError as error:
        raise SkillFormatError('SKILL.md 必须是 UTF-8 文本') from error
    if not document.markdown.strip():
        raise SkillFormatError('SKILL.md 正文不能为空')
    return package
