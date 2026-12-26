"""Shared text delivery rules for the working copy and its published file."""

from difflib import SequenceMatcher
from pathlib import Path
import re
import stat

from .file_evidence import FILE_EVIDENCE_LIMIT


class DeliveryConflict(ValueError):
    pass


def delivery_identity(path: Path) -> str:
    info = path.lstat()
    if (path.resolve() != path or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or not info.st_ino):
        raise DeliveryConflict('无法核对原文件身份或链接已变化')
    return f'{info.st_dev}:{info.st_ino}'


def require_delivery_version(path: Path, identity: str | None, content: str) -> None:
    if not identity or delivery_identity(path) != identity or delivery_text(path) != content:
        raise DeliveryConflict('文件在保存前发生变化，请核对磁盘版本')


def delivery_text(path: Path) -> str:
    if path.resolve() != path or not path.is_file():
        raise DeliveryConflict('产物路径或文件类型已变化')
    with path.open('rb') as stream:
        raw = stream.read(FILE_EVIDENCE_LIMIT + 1)
    if len(raw) > FILE_EVIDENCE_LIMIT or b'\0' in raw:
        raise DeliveryConflict('产物超出可合并的文本范围')
    return raw.decode('utf-8')


def merge_delivery(base: str, current: str, draft: str) -> str:
    if current == draft or draft == base:
        return current
    if current == base:
        return draft
    lines = base.splitlines(keepends=True)

    def changes(text):
        replacement = text.splitlines(keepends=True)
        # Bound the cost of SequenceMatcher for files with many repeating lines.
        if len(lines) > 4000 or len(replacement) > 4000:
            raise DeliveryConflict('文件行数超出自动合并范围')
        return [(start, end, replacement[first:last])
                for operation, start, end, first, last in SequenceMatcher(None, lines, replacement).get_opcodes()
                if operation != 'equal']

    combined = []
    for change in sorted(changes(current) + changes(draft)):
        if combined:
            previous = combined[-1]
            if change == previous:
                continue
            same_insertion = change[0] == change[1] == previous[0] == previous[1]
            if change[0] < previous[1] or same_insertion:
                raise DeliveryConflict('手动修改与本轮修改涉及同一处')
        combined.append(change)
    for start, end, replacement in reversed(combined):
        lines[start:end] = replacement
    return ''.join(lines)


def delivery_title(session_name: str | None, goal: str, filename: str | None) -> str:
    if session_name:
        return session_name
    if filename and Path(filename).stem:
        return Path(filename).stem
    opening = re.split(r'[。！？!?\n]', goal, maxsplit=1)[0]
    meaningful = re.search(r'(?:生成|写(?:一份)?|整理(?:成)?|起草|制作)\s*(?:一份|一篇|一个)?\s*([^，,；;]{2,24})(?:[，,；;]|$)', opening)
    return meaningful[1].strip() if meaningful else opening[:24]
