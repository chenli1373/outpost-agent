"""从公开 GitHub 仓库的固定提交读取 Skill 包。"""

from http.client import HTTPException
from io import BytesIO
from pathlib import PurePosixPath
import re
from stat import S_IFMT, S_IFREG
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from zipfile import BadZipFile, ZipFile
import zlib

from ..capabilities.network import fetch_bytes
from ..persistence.database import StateConflict
from .loader import SkillFormatError, parse
from .package import MAX_ENTRIES, MAX_FILE_BYTES, MAX_PACKAGE_BYTES, PackageFile, SkillPackage
from .names import repository_namespace

NAME = re.compile(r'[a-z0-9][a-z0-9_-]{0,99}')
SHA = re.compile(r'[0-9a-f]{40}')
_REPO = re.compile(r'([a-zA-Z0-9][a-zA-Z0-9-]{0,38})/([a-zA-Z0-9_.-]{1,100})')


def repository_name(repository):
    repository = repository.strip().removeprefix('git@github.com:').removeprefix('ssh://git@github.com/')
    if repository.startswith('https://'):
        url = urlsplit(repository)
        if url.netloc != 'github.com' or url.query or url.fragment:
            raise StateConflict('请指定公开 GitHub 仓库根链接或 owner/repo')
        repository = url.path.removeprefix('/').removesuffix('/')
    repository = repository.removesuffix('.git')
    match = _REPO.fullmatch(repository)
    if not match or match[2] in {'.', '..'}:
        raise StateConflict('请指定公开 GitHub 仓库根链接或 owner/repo')
    return repository.lower()


def _get(url, limit, deadline, *, accept=None):
    for attempt in range(2):
        try:
            _, raw = fetch_bytes(url, limit, direct=True, deadline=deadline, accept=accept)
            break
        except HTTPError as error:
            error.close()
            raise
        except (OSError, HTTPException):
            if attempt == 1:
                raise
    if len(raw) > limit:
        raise StateConflict('GitHub 响应超过大小限制')
    return raw


def _regular(info):
    return not info.is_dir() and S_IFMT(info.external_attr >> 16) in (0, S_IFREG)


def _members(archive):
    entries = archive.infolist()
    if len(entries) > 20000:
        raise StateConflict('GitHub 仓库目录项超过限制')
    roots, files = set(), {}
    for info in entries:
        path = info.orig_filename.removesuffix('/')
        pieces = path.split('/')
        if any(not part or part in {'.', '..'} or not part.isprintable() or '\\' in part or ':' in part
               for part in pieces):
            raise StateConflict('GitHub 归档包含无效路径')
        roots.add(pieces[0])
        if len(pieces) == 1:
            if not info.is_dir():
                raise StateConflict('GitHub 归档缺少统一根目录')
            continue
        path = '/'.join(pieces[1:])
        if path in files:
            raise StateConflict('GitHub 归档包含重复路径')
        files[path] = info
    if len(roots) != 1:
        raise StateConflict('GitHub 归档缺少统一根目录')
    return files


def _scan(archive, members):
    candidates = []
    total = 0
    for path, info in sorted(members.items()):
        if PurePosixPath(path).name != 'SKILL.md' or not _regular(info) or info.file_size > MAX_FILE_BYTES:
            continue
        total += info.file_size
        if total > MAX_PACKAGE_BYTES:
            raise StateConflict('GitHub 仓库的 Skill 入口超过扫描额度')
        try:
            document = parse(archive.read(info).decode('utf-8'))
        except (SkillFormatError, UnicodeError):
            continue
        folder = PurePosixPath(path).parent.as_posix()
        name = document.metadata.get('name', PurePosixPath(folder).name)
        if isinstance(name, str) and NAME.fullmatch(name) and document.markdown.strip():
            candidates.append({'name': name, 'path': folder})
    if not candidates:
        raise StateConflict('仓库中没有有效的 SKILL.md')
    return candidates


def _package(archive, members, selected, candidates):
    folder = selected['path']
    prefix = '' if folder == '.' else folder + '/'
    nested = tuple(item['path'] + '/' for item in candidates
                   if item['path'] != folder and item['path'].startswith(prefix))
    entries = {path[len(prefix):]: info for path, info in members.items()
               if path.startswith(prefix) and path != folder and not path.startswith(nested)}
    if len(entries) > MAX_ENTRIES or sum(info.file_size for info in entries.values()) > MAX_PACKAGE_BYTES:
        raise StateConflict('选中的 Skill 包超过大小或目录项限制')
    files = []
    for path, info in sorted(entries.items()):
        if info.is_dir():
            continue
        if path == 'provenance.json' or not _regular(info) or info.file_size > MAX_FILE_BYTES:
            raise StateConflict(f'Skill 包含不支持的文件：{path}')
        files.append(PackageFile(path, archive.read(info)))
    return SkillPackage(tuple(files))


def _github_packages(repository, *, targets, ref):
    repository = repository_name(repository)
    if not isinstance(ref, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,199}', ref) or any(
            part in {'', '.', '..'} for part in ref.split('/')):
        raise StateConflict('GitHub ref 无效')
    deadline = monotonic() + 75
    try:
        # 已确认的完整提交号直接取固定归档；仅对分支和标签查询一次提交号。
        commit = ref
        if not SHA.fullmatch(ref):
            commit = _get(f'https://api.github.com/repos/{repository}/commits/{quote(ref, safe="")}',
                          128, deadline, accept='application/vnd.github.sha').decode('ascii').strip()
            if not SHA.fullmatch(commit):
                raise StateConflict('GitHub 未返回有效的提交号')
        with ZipFile(BytesIO(_get(f'https://codeload.github.com/{repository}/zip/{commit}', MAX_PACKAGE_BYTES, deadline))) as archive:
            if archive.comment != commit.encode('ascii'):
                raise StateConflict('GitHub 归档与确认的提交号不一致')
            members = _members(archive)
            candidates = _scan(archive, members)
            source = {'kind': 'github', 'repository': repository, 'url': f'https://github.com/{repository}',
                      'storage_namespace': repository_namespace(repository), 'commit': commit}
            packages = []
            remaining = MAX_PACKAGE_BYTES
            for target in targets:
                matches = [item for item in candidates if (item == target if isinstance(target, dict)
                           else target in (item['name'], item['path']))]
                if len(matches) != 1:
                    raise StateConflict(f'仓库中未找到唯一的 Skill：{target}，请重新核对名称和路径')
                selected = matches[0]
                package = _package(archive, members, selected, candidates)
                remaining -= sum(len(file.content) for file in package.files)
                if remaining < 0:
                    raise StateConflict('所选 Skill 总大小超出限制，请分批更新')
                packages.append((selected, package))
            return source, candidates, packages
    except (OSError, HTTPException, ValueError, KeyError, TypeError, BadZipFile, zlib.error, RuntimeError) as error:
        if isinstance(error, StateConflict):
            raise
        raise StateConflict(f'无法读取 GitHub 仓库 {repository}：{error}') from error


def github_skill(repository, *, skill=None, ref='HEAD'):
    source, candidates, packages = _github_packages(repository, targets=[] if skill is None else [skill], ref=ref)
    if not packages:
        return source, candidates, None, None
    selected, package = packages[0]
    return source | {'license': package.document.metadata.get('license')}, candidates, selected, package


def github_updates(repository, commit, targets):
    if not SHA.fullmatch(commit) or not targets:
        raise StateConflict('请选择已核对的仓库提交号和更新版本')
    return _github_packages(repository, targets=targets, ref=commit)
