"""Read the main checkout and registered linked checkouts from local Git."""

from hashlib import sha256
import os
from pathlib import Path
import subprocess


def is_git_marker(marker):
    """Validate a .git directory or gitfile with Git's repository rules."""
    if not (marker.is_dir() or marker.is_file()):
        return False
    try:
        result = subprocess.run(['git', 'rev-parse', '--resolve-git-dir', marker],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _legacy_worktrees(directory):
    # Older Git writes paths verbatim in its line-based porcelain format.
    result = subprocess.run(['git', '-C', directory, 'rev-parse', '--git-common-dir'],
                            capture_output=True, timeout=3)
    if result.returncode or not result.stdout.endswith(b'\n'):
        return None, []
    common = (Path(directory) / os.fsdecode(result.stdout.removesuffix(b'\n'))).resolve()
    main = None
    bare = subprocess.run(['git', '--git-dir', common, 'rev-parse', '--is-bare-repository'],
                          capture_output=True, timeout=3)
    if bare.returncode == 0 and bare.stdout == b'false\n':
        main = common.parent if common.name == '.git' else common

    linked = []
    for entry in sorted((common / 'worktrees').glob('*/gitdir')):
        try:
            if entry.is_symlink() or not entry.is_file():
                continue
            pointer = entry.read_bytes()
            marker = Path(os.fsdecode(pointer.removesuffix(b'\n')))
            if (not marker.is_absolute() or marker.name != '.git'
                    or marker.is_symlink() or not marker.is_file()):
                continue
            if marker.read_bytes().removesuffix(b'\n') == b'gitdir: ' + os.fsencode(entry.parent):
                linked.append(marker.parent)
        except OSError:
            continue
    return main, linked


def git_worktrees(directory):
    """Return (main checkout or None, linked checkouts) for this repository."""
    try:
        result = subprocess.run(['git', '-C', directory, 'worktree', 'list', '--porcelain', '-z'],
                                capture_output=True, timeout=3)
        if result.returncode == 129:
            return _legacy_worktrees(directory)
    except (OSError, subprocess.TimeoutExpired):
        return None, []
    if result.returncode:
        return None, []

    main = None
    linked = []
    for index, record in enumerate(result.stdout.split(b'\0\0')):
        header, _, attributes = record.partition(b'\0')
        flags = {attribute.partition(b' ')[0] for attribute in attributes.split(b'\0')}
        if not header.startswith(b'worktree ') or flags & {b'bare', b'prunable'}:
            continue
        root = Path(os.fsdecode(header.removeprefix(b'worktree ')))
        if not root.is_absolute():
            continue
        if index == 0:
            main = root
        else:
            linked.append(root)
    return main, linked


def worktree_roots(directory):
    main, linked = git_worktrees(directory)
    return [root for root in (main, *linked) if root is not None and root.is_dir()]


def git_branch_digest(directory):
    """Identify the current branch within its repository, across linked worktrees."""
    try:
        ref = subprocess.run(['git', '-C', directory, 'symbolic-ref', '--quiet', 'HEAD'],
                             capture_output=True, timeout=3)
        if ref.returncode or not ref.stdout.startswith(b'refs/heads/'):
            return None
        common = subprocess.run(['git', '-C', directory, 'rev-parse', '--git-common-dir'],
                                capture_output=True, timeout=3)
        if common.returncode or not common.stdout.endswith(b'\n'):
            return None
        root = (Path(directory) / os.fsdecode(common.stdout.removesuffix(b'\n'))).resolve()
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return None
    return sha256(os.fsencode(root) + b'\0' + ref.stdout.removesuffix(b'\n')).hexdigest()


def worktree_location(project_key):
    directory = Path(project_key)
    if not directory.is_absolute() or str(directory) != project_key:
        return None
    try:
        if directory.resolve(strict=True) != directory or not directory.is_dir():
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    roots = [root for root in worktree_roots(directory) if directory.is_relative_to(root)]
    if roots:
        root = max(roots, key=lambda item: len(item.parts))
        location = {'root_digest': sha256(os.fsencode(root)).hexdigest(),
                    'relative_directory': str(directory.relative_to(root))}
        if branch := git_branch_digest(directory):
            location['branch_digest'] = branch
        return location
    return None
