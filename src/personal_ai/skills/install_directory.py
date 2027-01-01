"""共享目录保存当前安装，隐藏目录保存历史包。"""

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import uuid4

from ..file_lock import acquire_lock
from ..persistence.database import StateConflict
from .github import NAME, repository_name
from .loader import SkillFormatError
from .names import repository_namespace
from .personal_rules import AUTO, DEFAULT_RULES
from .package import MAX_ENTRIES, SkillPackage, read_package


def _json(path):
    try:
        if path.is_file() and not path.is_symlink() and path.stat().st_size <= 2 * 1024 * 1024:
            data = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                return data
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def _write_json(path, data):
    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _directory(path):
    return not path.is_symlink() and path.is_dir()


class InstallDirectory:
    def __init__(self, root):
        self.root = Path(root).expanduser().absolute()

    @contextmanager
    def locked(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not _directory(self.root):
            raise StateConflict('Skill 安装根目录不可为符号链接')
        lock = self.root / '.lock'
        if lock.is_symlink():
            raise StateConflict('Skill 安装锁不可为符号链接')
        with lock.open('a') as stream:
            acquire_lock(stream)
            yield

    def _repo(self, source):
        repository = source['repository']
        base = repository_namespace(repository)
        if not base:
            raise StateConflict('GitHub 仓库身份无法生成稳定的 Skill 命名空间')
        for path in sorted(self.root.iterdir()):
            if _directory(path) and _json(path / 'repository.json').get('repository') == repository:
                return path
        # 兼容早期 owner--repo 目录；找到后由启动迁移归并到新的 owner-repo 形式。
        legacy = repository.replace('/', '--')
        for name in (base, legacy, base + '--' + sha256(source['url'].encode()).hexdigest()[:8]):
            path = self.root / name
            if not path.exists() and not path.is_symlink():
                return path
        raise StateConflict('GitHub 仓库安装目录被其他来源占用')

    def _inventory(self, repo, source, candidates):
        installed = []
        for path in sorted(repo.iterdir()):
            if path.name.startswith('.') or not _directory(path):
                continue
            meta = _json(path / 'provenance.json')
            if meta.get('repository') == source['repository'] and isinstance(meta.get('name'), str) and isinstance(meta.get('path'), str):
                installed.append({'name': meta['name'], 'path': meta['path'], 'directory': path.name})
        _write_json(repo / 'repository.json', {
            'repository': source['repository'], 'url': source['url'],
            'storage_namespace': repo.name,
            'owner': source['repository'].split('/')[0], 'name': source['repository'].split('/')[1],
            'scanned': candidates, 'installed': installed,
        })

    def publish_local(self, source, package, *, alias, register):
        """Place a local external import in one managed namespace.

        A local source has no trustworthy owner/repository metadata.  It is
        therefore kept under ``external-local`` instead of being falsely
        attributed to a GitHub repository.  A later explicit repository
        install can still acquire the same Skill as a separate, traceable
        identity.
        """
        namespace = source.get('storage_namespace') or 'external-local'
        if not NAME.fullmatch(namespace.replace('-', '_')):
            raise StateConflict('本地外部 Skill 命名空间无效')
        group = self.root / namespace
        if group.exists() and not _directory(group):
            raise StateConflict(f'Skill 外部分组目录不可用：{group}')
        group.mkdir(mode=0o700, exist_ok=True)
        manifest = _json(group / 'repository.json')
        target = group / alias
        if target.is_symlink() or target.exists() and (not _directory(target) or
                _json(target / 'provenance.json').get('path') != source['path']):
            raise StateConflict(f'Skill 目录已被其他文件占用：{target}')
        meta = source | {'kind': 'local', 'storage_namespace': namespace,
                         'name': alias, 'content_sha256': package.digest,
                         'install_path': target.relative_to(self.root).as_posix()}
        with TemporaryDirectory(prefix='.prepare-', dir=group) as temporary:
            staged = Path(temporary) / alias
            staged.mkdir()
            for item in package.files:
                path = staged / item.path
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(item.content)
            _write_json(staged / 'provenance.json', meta)
            previous = self._archive(target) if _directory(target) else None
            if previous:
                target.rename(previous)
            try:
                staged.rename(target)
                installed = [item for item in manifest.get('installed', [])
                             if item.get('name') != alias]
                installed.append({'name': alias, 'path': alias,
                                  'directory': alias, 'content_sha256': package.digest})
                _write_json(group / 'repository.json', {
                    'kind': 'local-external-group', 'storage_namespace': namespace,
                    'installed': sorted(installed, key=lambda item: item['name']),
                })
                return register(package, meta)
            except Exception:
                if target.exists():
                    target.rename(staged)
                if previous:
                    previous.rename(target)
                if manifest:
                    _write_json(group / 'repository.json', manifest)
                else:
                    (group / 'repository.json').unlink(missing_ok=True)
                raise

    def migrate_repository_layout(self):
        """Normalize legacy repository folders without guessing any source identity."""
        with self.locked():
            for current in tuple(sorted(self.root.iterdir())):
                if not _directory(current):
                    continue
                manifest = _json(current / 'repository.json')
                repository = manifest.get('repository')
                desired_name = repository_namespace(repository)
                if not desired_name or current.name == desired_name:
                    continue
                target = self.root / desired_name
                if target.exists() or target.is_symlink():
                    target_manifest = _json(target / 'repository.json')
                    if target_manifest.get('repository') != repository:
                        continue  # 不同仓库规范名相同，保留已分配的稳定目录。
                    # Do not silently merge two independently managed trees.
                    raise StateConflict(f'Skill 仓库存在重复安装目录：{current.name} 和 {target.name}')
                current.rename(target)
                manifest['storage_namespace'] = desired_name
                _write_json(target / 'repository.json', manifest)

    def _archive(self, directory):
        parent = directory.parent / '.archive'
        parent.mkdir(mode=0o700, exist_ok=True)
        if not _directory(parent):
            raise StateConflict('Skill 归档目录不可为符号链接')
        return parent / (directory.name + '--' + uuid4().hex)

    def publish(self, source, candidates, selected, package, *, register, alias=None):
        repo = self._repo(source)
        existing = _directory(repo)
        directory = repo / selected['name']
        for child in sorted(repo.iterdir()) if existing else ():
            if _directory(child) and not child.name.startswith('.'):
                meta = _json(child / 'provenance.json')
                if meta.get('repository') == source['repository'] and meta.get('path') == selected['path'] and meta.get('name') == selected['name']:
                    directory = child
                    break
        else:
            if directory.exists() or directory.is_symlink():
                suffix = sha256((selected['path'] + ':' + selected['name']).encode()).hexdigest()[:8]
                directory = repo / (selected['name'] + '--' + suffix)
                if directory.exists() or directory.is_symlink():
                    raise StateConflict('Skill 安装目录被其他来源占用')
        scanned_before = _json(repo / 'repository.json').get('scanned', [])
        meta = source | selected | {'content_sha256': package.digest, 'storage_namespace': repo.name,
                                   'install_path': directory.relative_to(self.root).as_posix()}
        previous_alias = _json(directory / 'provenance.json').get('alias') if _directory(directory) else None
        if alias or previous_alias:
            meta['alias'] = alias or previous_alias
        with TemporaryDirectory(prefix='.prepare-', dir=self.root) as temp:
            staged = Path(temp) / directory.name
            staged.mkdir()
            for item in package.files:
                target = staged / item.path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(item.content)
            _write_json(staged / 'provenance.json', meta)
            previous = None
            if _directory(directory):
                current = next((entry for entry in self.entries() if entry[0] == directory), None)
                if current and current[1].digest == package.digest and current[2].get('commit') == meta['commit'] and current[2].get('alias') == meta.get('alias'):
                    return register(package, meta)
                previous = self._archive(directory)
            repo.mkdir(mode=0o700, exist_ok=True)
            if previous:
                directory.rename(previous)
            try:
                staged.rename(directory)
                self._inventory(repo, source, candidates)
                return register(package, meta)
            except Exception:
                if directory.exists():
                    directory.rename(staged)
                if previous:
                    previous.rename(directory)
                if existing:
                    self._inventory(repo, source, scanned_before)
                else:
                    (repo / 'repository.json').unlink(missing_ok=True)
                    repo.rmdir()
                raise

    @property
    def personal(self):
        return self.root / 'personal'

    def personal_group(self):
        # An older, flat Skill can itself be named personal.
        return (_directory(self.root) and _directory(self.personal)
                and not any((self.personal / name).exists() or (self.personal / name).is_symlink()
                            for name in ('SKILL.md', 'repository.json')))

    def rule_file(self, name):
        folder = self.root / '.personal-rules'
        if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
            raise StateConflict('个人技能验收规则目录不可用')
        return folder / (name + '.json')

    def personal_rules(self, name, digest, *, updating=False):
        path = self.rule_file(name)
        if not path.exists() and not path.is_symlink():
            return None
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 7 * 1024 * 1024:
                raise ValueError
            data = json.loads(path.read_text(encoding='utf-8'))
            content = data['text'].encode('utf-8')
            if data.get('automatic') and (updating or data['package'] == digest):
                if (content, data['digest']) != DEFAULT_RULES[1:]:
                    raise ValueError
                return DEFAULT_RULES
            if (data['package'] != digest or sha256(content).hexdigest() != data['digest']
                    or not data['text'].strip() or len(content) > 1024 * 1024):
                raise ValueError
            return str(path), content, data['digest']
        except (ValueError, KeyError, TypeError, AttributeError, OSError, RecursionError) as error:
            raise StateConflict('共享技能与验收规则不匹配，请从原目录重新同步。') from error

    def previous_import(self, name, source, *, rules_path=False):
        path = self.rule_file(name)
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 7 * 1024 * 1024:
            return None
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            if data.get('source_hash') == sha256(source.encode()).hexdigest():
                if not rules_path:
                    return data.get('package')
                linked = data.get('rules_path')
                if linked is None:
                    return None
                for item in (self.root, path.parent, path):
                    stat = item.stat()
                    if stat.st_uid != os.getuid() or stat.st_mode & 0o022:
                        raise StateConflict('共享规则来源权限异常，请重新指定规则文件。')
                if (not isinstance(linked, str) or not Path(linked).is_absolute()
                        or data.get('link_digest') != sha256(os.fsencode(source + '\0' + linked)).hexdigest()):
                    raise StateConflict('共享规则路径已变化，请重新指定规则文件。')
                return linked
        except StateConflict:
            raise
        except (ValueError, AttributeError, OSError, RecursionError):
            return None

    def register_personal(self, name, digest, rules, register, *, source=None):
        # 调用方持有安装锁。规则在包外，不能作为技能文件交给模型改写。
        rules = rules or DEFAULT_RULES
        path = self.rule_file(name)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_size > 7 * 1024 * 1024)):
            raise StateConflict('共享规则文件不可用')
        previous = path.read_bytes() if path.exists() else None
        if rules[0] == str(path):
            return register()
        if rules[0] == AUTO and previous and not source:
            # 从 personal/ 重新导入时保留原始来源，供下一次跨实例更新核对。
            prior = _json(path)
            if prior.get('automatic') and prior.get('package') == digest:
                return register()
        record = dict(package=digest, text=rules[1].decode('utf-8'), digest=rules[2])
        if rules[0] == AUTO:
            record['automatic'] = True
        if source:
            record['source_hash'] = sha256(source.encode()).hexdigest()
        if source and rules[0] != AUTO:
            record['rules_path'] = rules[0]
            record['link_digest'] = sha256(os.fsencode(source + '\0' + rules[0])).hexdigest()
        _write_json(path, record)
        try:
            return register()
        except Exception:
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                with NamedTemporaryFile(dir=path.parent, delete=False) as backup:
                    backup.write(previous)
                Path(backup.name).replace(path)
            raise

    @contextmanager
    def move_personal(self, name, identity, digest, rules_digest, *, restore):
        """安装锁内移动两份文件。数据库提交失败时按相反顺序恢复。"""
        if not self.personal_group() or not identity.isalnum() or Path(name).name != name or name in ('', '.', '..'):
            raise StateConflict('个人技能目录不可用')
        folder = self.personal / name
        rule = self.rule_file(name)
        archive = self.root / '.personal-archive'
        archive.mkdir(mode=0o700, exist_ok=True)
        if not _directory(archive):
            raise StateConflict('个人技能归档目录不可用')
        moves = [(folder, archive / identity), (rule, archive / (identity + '.json'))]
        if restore:
            moves = [(dst, src) for src, dst in moves]
        if any(dst.exists() or dst.is_symlink() or src.is_symlink() for src, dst in moves):
            raise StateConflict('个人技能或规则位置已被占用，请先核对。')
        moved = []
        try:
            if not restore:
                self._verify_pair(name, folder, digest, rules_digest)
            for src, dst in moves:
                src.rename(dst)
                moved.append((src, dst))
            if restore:
                self._verify_pair(name, folder, digest, rules_digest)
            yield
        except BaseException:
            for src, dst in reversed(moved):
                dst.rename(src)
            raise

    def _verify_pair(self, name, folder, digest, rules_digest):
        rules = self.personal_rules(name, digest)
        if not rules or rules[2] != rules_digest or read_package(folder).digest != digest:
            raise StateConflict('个人技能或验收规则已变化，请先同步后再操作。')

    def publish_personal(self, name, package, register, *, previous=None):
        """Publish the exact bytes approved for import. Never replace independent edits."""
        with self.locked():
            if not self.personal.exists() and not self.personal.is_symlink():
                self.personal.mkdir(mode=0o700)
            if not self.personal_group():
                raise StateConflict('个人 Skill 目录被占用或为符号链接，请检查 personal/')
            target = self.personal / name
            if target.is_symlink():
                raise StateConflict('个人 Skill 不能是符号链接')
            backup = None
            if target.exists():
                try:
                    digest = read_package(target).digest
                except SkillFormatError as error:
                    raise StateConflict('个人 Skill 目录已占用，未覆盖') from error
                if digest == package.digest:
                    return register(target)
                if digest != previous:
                    raise StateConflict('个人 Skill 同名或已在本地修改，未覆盖，请检查 personal/ 下的文件')
                backup = self._archive(target)
            with TemporaryDirectory(prefix='.staging-', dir=self.personal) as temp:
                staged = Path(temp) / 'package'
                for item in package.files:
                    path = staged / item.path
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(item.content)
                if backup:
                    target.rename(backup)
                try:
                    staged.rename(target)
                    try:
                        return register(target)
                    except Exception:
                        target.rename(staged)
                        raise
                except Exception:
                    if backup:
                        backup.rename(target)
                    raise

    def paths(self):
        if not _directory(self.root):
            return
        for outer in sorted(self.root.iterdir()):
            if not _directory(outer) or outer.name.startswith('.'):
                continue
            if outer == self.personal and self.personal_group():
                continue  # Personal sources require confirmation, never auto-register as external.
            if _json(outer / 'repository.json'):
                yield from (child for child in sorted(outer.iterdir())
                            if not child.name.startswith('.') and _directory(child))
            else:
                yield outer

    @staticmethod
    def _read(directory):
        package = read_package(directory)
        meta = _json(directory / 'provenance.json')
        return package, meta

    @staticmethod
    def fingerprint(directory):
        """仅用于列表失效检测；执行仍核对冻结包的摘要。"""
        def fail(error):
            raise error

        def stamp(info):
            return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns

        try:
            manifest = directory.parent / 'repository.json'
            records = [stamp(manifest.lstat()) if manifest.exists() else None, stamp(directory.lstat())]
            for path, dirs, files, fd in os.fwalk(directory, onerror=fail, follow_symlinks=False):
                if len(records) + len(dirs) + len(files) > MAX_ENTRIES + 2:
                    return None
                dirs.sort()
                for name in dirs + sorted(files):
                    records.append((path, name, stamp(os.stat(name, dir_fd=fd, follow_symlinks=False))))
            return tuple(records)
        except (OSError, RecursionError):
            return None

    def entries(self, paths=None, *, diagnostics=None):
        for directory in self.paths() if paths is None else paths:
            relative = directory.relative_to(self.root).as_posix()
            try:
                package, meta = self._read(directory)
                if meta.get('kind') == 'github' and directory.parent != self.root:
                    repo = repository_name(meta['repository'])
                    if (_json(directory.parent / 'repository.json').get('repository') != repo
                            or meta.get('url') != f'https://github.com/{repo}'
                            or not isinstance(meta.get('path'), str) or not NAME.fullmatch(meta['name'])):
                        raise StateConflict('Skill 来源或目录与安装记录不符')
                    package = SkillPackage(tuple(item for item in package.files if item.path != 'provenance.json'))
                    if meta.get('content_sha256') != package.digest:
                        raise StateConflict('安装包资源缺失或内容已变化，摘要与安装记录不符')
                    meta = meta | {'install_path': relative}
                elif meta.get('kind') == 'local' and directory.parent != self.root:
                    if meta.get('install_path') != relative:
                        raise StateConflict('Skill 来源或目录与安装记录不符')
                    if not isinstance(meta.get('path'), str) or not meta.get('path'):
                        raise StateConflict('Skill 来源或目录与安装记录不符')
                    package = SkillPackage(tuple(item for item in package.files if item.path != 'provenance.json'))
                    if meta.get('content_sha256') != package.digest:
                        raise StateConflict('安装包资源缺失或内容已变化，摘要与安装记录不符')
                    meta = meta | {'install_path': relative}
                elif directory.parent == self.root and not meta.get('repository'):
                    name = package.document.metadata.get('name', directory.name)
                    if not isinstance(name, str) or not NAME.fullmatch(name):
                        raise StateConflict('Skill 来源或目录与安装记录不符')
                    meta = {'kind': 'filesystem', 'name': name, 'install_path': relative,
                            'content_sha256': package.digest}
                else:
                    raise StateConflict('Skill 来源信息缺失或损坏')
                yield directory, package, meta
            except (OSError, KeyError, TypeError, AttributeError, SkillFormatError, StateConflict) as error:
                if diagnostics is not None:
                    diagnostics[relative] = (str(error) if isinstance(error, (StateConflict, SkillFormatError))
                                             else '目录不可读或来源元数据无效')

    def archive(self, source, *, restore=False):
        relative = Path(source['install_path'])
        if relative.is_absolute() or '..' in relative.parts:
            raise StateConflict('Skill 安装路径无效')
        current = self.root / relative
        if not _directory(current.parent):
            raise StateConflict('Skill 安装父目录不可用')
        if restore:
            archive = current.parent / '.archive'
            if not _directory(archive) or current.exists() or current.is_symlink():
                raise StateConflict('Skill 归档不可恢复或当前路径已被占用')
            candidates = sorted(archive.glob(current.name + '--*'), key=lambda p: p.stat().st_mtime, reverse=True)
            for path in candidates:
                try:
                    if not _directory(path):
                        continue
                    package, meta = self._read(path)
                    if source['kind'] in ('github', 'local'):
                        keys = ('repository', 'name', 'path') if source['kind'] == 'github' else ('path', 'install_path')
                        if any(meta.get(key) != source[key] for key in keys):
                            continue
                        package = SkillPackage(tuple(item for item in package.files if item.path != 'provenance.json'))
                    if package.digest == source['content_sha256']:
                        path.rename(current)
                        break
                except SkillFormatError:
                    continue
            else:
                raise StateConflict('找不到可恢复的 Skill 归档版本')
        elif _directory(current):
            current.rename(self._archive(current))
        manifest = _json(current.parent / 'repository.json')
        if source.get('repository') and manifest.get('repository') == source['repository']:
            self._inventory(current.parent, manifest, manifest.get('scanned', []))
        elif source['kind'] == 'local' and manifest:
            entries = [item for item in manifest.get('installed', []) if item['directory'] != current.name]
            if restore:
                entries.append(dict(name=current.name, path=current.name, directory=current.name,
                                    content_sha256=source['content_sha256']))
            _write_json(current.parent / 'repository.json', manifest | {'installed': sorted(entries, key=lambda x: x['name'])})
