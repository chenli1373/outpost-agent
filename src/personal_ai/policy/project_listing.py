"""Bounded directory views for a reviewed, interactive project read."""
import json
import os
import re
import stat
from contextlib import ExitStack
from fnmatch import fnmatchcase
from pathlib import Path

from ..domain.session import protected_project_path


def requested_directory(root, path, text, references, *, recursive=False):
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
        if not recursive and parent == relative and re.search(start + r'/[^/\s，。；、]+\.[a-zA-Z0-9]+' + end, text):
            return True
    return False


def view_depth(root, path, request, depth, *, contents=False):
    """Intersect requested depth with the existing grant, never widen a sibling lookup."""
    if not requested_directory(root, path, *request, recursive=contents):
        return 0
    if not contents and depth > 1 and not requested_directory(root, path, *request, recursive=True):
        return 1
    return depth


def directory_page(scope, arguments, policy, *, permitted_depth=None):
    root, path = Path(scope['root']), Path(scope['path'])
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    group = arguments.get('view') in {'search', 'batch'}
    query = '' if arguments.get('view') == 'search' else arguments.get('query', '').casefold()
    start = arguments.get('offset', 1) - 1
    limit = min(arguments.get('limit', 40), 6 if group else 64)
    rows = []
    requested = arguments.get('depth', 1)
    depth = requested if permitted_depth is None else min(requested, permitted_depth)
    if depth < 1:
        raise ValueError('directory_not_requested')
    pattern = arguments.get('glob', '*')
    remaining = 2048 if depth > 1 else 1024
    incomplete = depth_limited = False

    def visit(fd, folder, levels):
        nonlocal remaining, incomplete, depth_limited
        children = []
        with os.scandir(fd) as entries:
            for entry in entries:
                if remaining == 0:
                    incomplete = True
                    break
                remaining -= 1
                name = entry.name
                candidate = folder / name
                if name.startswith('.') or not name.isprintable() or protected_project_path(candidate):
                    continue
                try:
                    meta = entry.stat(follow_symlinks=False)
                    directory = stat.S_ISDIR(meta.st_mode)
                    if not directory and not (stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1):
                        continue
                    if not policy.visible_project_entry(candidate):
                        continue
                    if directory and levels > 1:
                        children.append((name, meta))
                    elif directory and depth > 1:
                        depth_limited = True
                    if (not group or not directory) and query in name.casefold() and fnmatchcase(name, pattern):
                        rows.append((str(candidate.relative_to(path)), None if directory else meta.st_size))
                except (OSError, RuntimeError, ValueError):
                    incomplete = True
        # Descend through checked descriptors only. Limit open handles to the active branch.
        for name, meta in sorted(children):
            if not remaining:
                incomplete = True
                break
            try:
                child = os.open(name, flags, dir_fd=fd)
                try:
                    if not os.path.samestat(os.fstat(child), meta):
                        raise ValueError('project_path_changed')
                    visit(child, folder / name, levels - 1)
                finally:
                    os.close(child)
            except OSError:
                incomplete = True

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
        visit(fd, path, depth)
    rows.sort()
    page = []
    files = []
    chars = 0
    for name, size in rows[start:start + limit]:
        line = json.dumps([name + '/'] if size is None else [name, size], ensure_ascii=False)
        if chars + len(line) > 3600:
            break
        page.append(line)
        if group:
            files.append(str(path / name))
        chars += len(line)
    header = ['可见条目（名称、字节数；/ 表示目录；不含隐藏、链接和受限项）']
    if depth > 1:
        header.append(f'相对路径，最多 {depth} 层，按条目名称匹配，不检索正文。')
    if depth < requested:
        header.append('本次只获准核对同一目录的条目，未查看子目录。')
        depth_limited = True
    if depth_limited and depth == requested:
        header.append('有更深层的子目录未展开，需要时请按子目录继续查找。')
    if incomplete:
        header.append('达到扫描上限或存在不可读取的目录，请缩小范围，不能据此判断文件不存在。')
    more = start + len(page) < len(rows)
    next_offset = start + len(page) + 1 if more else None
    if more:
        header.append(f'下一页 offset={next_offset}')
    return '\n'.join(header + (page or ['本页无匹配项'])), {
        **({'files': files} if group else {}),
        'kind': 'directory', 'depth': depth, 'count': len(page), 'next_offset': next_offset,
        'scan_incomplete': incomplete or depth_limited, 'truncated': incomplete or depth_limited or more,
    }
