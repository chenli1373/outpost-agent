"""Bounded directory views for a reviewed, interactive project read."""
import json
import os
import re
import stat
from contextlib import ExitStack
from pathlib import Path

from ..domain.session import protected_project_path


def requested_directory(root, path, text, references):
    """Narrow an existing project grant. Never derive a permission from prose."""
    if not path.is_relative_to(root):
        return False
    if any(path.is_relative_to(reference) for reference in references):
        return True
    # An absolute project path and its relative spelling name the same scope.
    text = text.replace(str(root) + '/', './')
    if path == root:
        return '当前目录' in text or str(root) in text
    # A named folder also covers its descendants. A named file permits
    # looking up siblings, not listing all ancestors or their subtrees.
    relative = path.relative_to(root)
    end = r'(?![a-zA-Z0-9_./-])'
    for parent in (relative, *relative.parents):
        if not parent.parts:
            break
        start = r'(?<![a-zA-Z0-9_./-])(?:\./)?' + re.escape(str(parent))
        if re.search(start + r'(?:/(?=\s|$|[，。；、])|)' + end, text):
            return True
        if parent == relative and re.search(start + r'/[^/\s，。；、]+\.[a-zA-Z0-9]+' + end, text):
            return True
    return False


def directory_page(scope, arguments, policy):
    root, path = Path(scope['root']), Path(scope['path'])
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    query = arguments.get('query', '').casefold()
    start = arguments.get('offset', 1) - 1
    limit = min(arguments.get('limit', 40), 64)
    rows = []
    scanned = 0
    with ExitStack() as stack:
        def enter(part, parent=None):
            fd = os.open(part, flags, dir_fd=parent)
            stack.callback(os.close, fd)
            return fd

        fd = enter('/')
        for part in root.parts[1:]:
            fd = enter(part, fd)
        identity = os.fstat(fd)
        if f'{identity.st_dev}:{identity.st_ino}' != scope['identity']:
            raise ValueError('project_identity_changed')
        for part in path.relative_to(root).parts:
            fd = enter(part, fd)
        entries = stack.enter_context(os.scandir(fd))
        for scanned, entry in enumerate(entries, 1):
            if scanned > 1024:
                break
            name = entry.name
            if (name.startswith('.') or not name.isprintable() or query not in name.casefold()
                    or protected_project_path(path / name)):
                continue
            try:
                meta = entry.stat(follow_symlinks=False)
                directory = stat.S_ISDIR(meta.st_mode)
                if not directory and not (stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1):
                    continue
                if not policy.visible_project_entry(path / name):
                    continue
            except (OSError, RuntimeError, ValueError):
                continue
            rows.append((name, None if directory else meta.st_size))
    rows.sort()
    page = []
    chars = 0
    for name, size in rows[start:start + limit]:
        line = json.dumps([name + '/'] if size is None else [name, size], ensure_ascii=False)
        if chars + len(line) > 3600:
            break
        page.append(line)
        chars += len(line)
    header = ['可见条目（名称、字节数；/ 表示目录；不含隐藏、链接和受限项）']
    if scanned > 1024:
        header.append('仅扫描前 1024 项，不能据此判断文件不存在。')
    if start + len(page) < len(rows):
        header.append(f'下一页 offset={start + len(page) + 1}')
    return '\n'.join(header + (page or ['本页无匹配项']))
