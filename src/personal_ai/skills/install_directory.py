"""共享目录保存当前安装，隐藏目录保存历史包。"""

from contextlib import contextmanager
from hashlib import sha256
import fcntl
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import uuid4

from ..persistence.database import StateConflict
from .github import NAME, SHA, repository_name
from .loader import SkillFormatError
from .personal_rules import AUTO, DEFAULT_RULES
from .package import SkillPackage, read_package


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
            fcntl.flock(stream, fcntl.LOCK_EX)
            yield

    def _repo(self, source):
        repository = source['repository']
        base = repository.replace('/', '--')
        for path in sorted(self.root.iterdir()):
            if _directory(path) and _json(path / 'repository.json').get('repository') == repository:
                return path
        for name in (base, base + '--' + sha256(source['url'].encode()).hexdigest()[:8]):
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
            'owner': source['repository'].split('/')[0], 'name': source['repository'].split('/')[1],
            'scanned': candidates, 'installed': installed,
        })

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
        meta = source | selected | {'content_sha256': package.digest,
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

    def migrate_flat(self, register, previous_sources):
        for directory in list(self.paths()):
            if directory.parent != self.root:
                continue
            try:
                package, meta = self._read(directory)
                if not meta.get('repository'):
                    recorded = previous_sources.get(package.digest, ())
                    if len(recorded) != 1:
                        continue
                    meta = recorded[0]
                repository = repository_name(meta['repository'])
                path, commit = meta['path'], meta['commit']
                name = package.document.metadata.get('name', directory.name)
                if not SHA.fullmatch(commit) or not NAME.fullmatch(name) or not isinstance(path, str) or not path:
                    continue
                url = f'https://github.com/{repository}'
                if meta.get('url', url) != url:
                    continue
                source = meta | {'kind': 'github', 'repository': repository, 'url': url}
                selected = {'name': name, 'path': path}
                repo = self._repo(source)
                if (repo / name).exists() or (repo / name).is_symlink():
                    continue
                package = SkillPackage(tuple(item for item in package.files if item.path != 'provenance.json'))
                original = self._archive(directory)
                directory.rename(original)
                try:
                    scanned = _json(repo / 'repository.json').get('scanned', [])
                    self.publish(source, [*scanned, selected] if selected not in scanned else scanned,
                                 selected, package, register=register)
                except Exception:
                    original.rename(directory)
                    raise
            except (OSError, KeyError, TypeError, AttributeError, SkillFormatError, StateConflict):
                continue

    def entries(self):
        for directory in self.paths():
            relative = directory.relative_to(self.root).as_posix()
            try:
                package, meta = self._read(directory)
                if meta.get('kind') == 'github' and directory.parent != self.root:
                    repo = repository_name(meta['repository'])
                    if (_json(directory.parent / 'repository.json').get('repository') != repo
                            or meta.get('url') != f'https://github.com/{repo}'
                            or not isinstance(meta.get('path'), str) or not NAME.fullmatch(meta['name'])):
                        continue
                    package = SkillPackage(tuple(item for item in package.files if item.path != 'provenance.json'))
                    if meta.get('content_sha256') != package.digest:
                        continue
                    meta = meta | {'install_path': relative}
                elif directory.parent == self.root:
                    name = package.document.metadata.get('name', directory.name)
                    if not isinstance(name, str) or not NAME.fullmatch(name):
                        continue
                    meta = {'kind': 'filesystem', 'name': name, 'install_path': relative,
                            'content_sha256': package.digest}
                else:
                    continue
                yield directory, package, meta
            except (OSError, KeyError, TypeError, AttributeError, SkillFormatError, StateConflict):
                continue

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
                    if source['kind'] == 'github':
                        if any(meta.get(key) != source[key] for key in ('repository', 'name', 'path')):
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
        if source['kind'] == 'github':
            self._inventory(current.parent, source, _json(current.parent / 'repository.json').get('scanned', []))
