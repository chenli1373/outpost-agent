"""统一 Skill 身份及原始安装快照，版本正文复用现有版本表。"""

from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from stat import S_ISREG
from tempfile import TemporaryDirectory
from contextlib import ExitStack, contextmanager
from uuid import uuid4

from ..artifacts.delivery_validation import OFFICE_PACKAGES
from ..adapters.git_worktrees import git_worktrees, is_git_marker
from ..persistence.database import StateConflict
from . import identity as identities
from .github import github_skill, github_updates, repository_name
from .install_directory import InstallDirectory
from .names import qualified_alias, repository_namespace
from .loader import SkillFormatError, parse
from .package import MAX_FILE_BYTES, PackageFile, SkillPackage, read_package
from .path_scope import skill_path_patterns
from .personal_rules import AUTO, DEFAULT_RULES
from .registry import initialize_version_tables


_SKILL_ALIAS = re.compile(r'[a-z0-9][a-z0-9_-]{0,99}')


_DEFAULT_INSTALLATION_ROW = '''SELECT v.rowid FROM skill_installations v
    WHERE v.skill_id=l.id AND v.status IN ('pending','verified')
      AND json_extract(v.source,'$.kind')!='rsi_candidate'
    ORDER BY (v.version IS l.local_default_version) DESC, v.rowid DESC LIMIT 1'''


def _invocation_flag(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        value = value.lower()
        if value in ('true', 'yes', 'on', '1'):
            return True
        if value in ('false', 'no', 'off', '0'):
            return False
    # SQLite JSON extraction also returns genuine booleans as integers.
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return None


def _first_skill_line(markdown):
    return next((line.strip()[:1536] for line in markdown.splitlines() if line.strip()), '')


def _invocation_metadata(metadata, markdown=''):
    description = metadata.get('description')
    if not isinstance(description, str) or not description.strip():
        description = _first_skill_line(markdown)
    trigger = metadata.get('when_to_use')
    parts = [description.strip()]
    if isinstance(trigger, str):
        parts.append(trigger.strip())
    description = ' '.join(part for part in parts if part)[:1536]
    item = {'description': description} if description else {}
    # Keep the catalog lightweight: structured routing hints are copied, but
    # the Skill body and resources remain lazy. Old Skills simply omit these
    # fields and continue to use their description as a fallback signal.
    for field in ('file_extensions', 'intent_verbs', 'output_formats'):
        value = metadata.get(field)
        if isinstance(value, str):
            value = [part.strip() for part in value.split(',') if part.strip()]
        if isinstance(value, (list, tuple)):
            values = [str(part).strip().lower().lstrip('.') for part in value
                      if isinstance(part, (str, int)) and str(part).strip()]
            if values:
                item[field] = values[:64]
    auto_use = metadata.get('auto_use')
    if isinstance(auto_use, bool):
        item['auto_use'] = auto_use
    priority = metadata.get('priority')
    if isinstance(priority, int) and not isinstance(priority, bool):
        item['priority'] = max(-100, min(100, priority))
    hint = metadata.get('argument-hint')
    if isinstance(hint, str) and hint.strip():
        item['argument-hint'] = hint.strip()
    return item


_INSTALLATIONS = """CREATE TABLE IF NOT EXISTS skill_installations (
                    version TEXT PRIMARY KEY REFERENCES skill_versions(id),
                    skill_id TEXT NOT NULL REFERENCES skill_library(id),
                    digest TEXT NOT NULL,
                    source TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending','verified','rejected')),
                    listing_fallback TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );"""


def _migrate_rule_versions(db):
    # 同一份包可有多版冻结规则。保留 rowid，旧库按它选择默认版本。
    if any(index['origin'] == 'u' for index in db.execute('PRAGMA index_list(skill_installations)')):
        db.execute('PRAGMA foreign_keys=OFF')
        try:
            db.execute('BEGIN IMMEDIATE')
            if any(index['origin'] == 'u' for index in db.execute('PRAGMA index_list(skill_installations)')):
                db.execute(_INSTALLATIONS.replace('IF NOT EXISTS skill_installations', 'new_skill_installations'))
                fields = 'rowid,version,skill_id,digest,source,status,listing_fallback,created_at'
                db.execute(f'INSERT INTO new_skill_installations({fields}) SELECT {fields} FROM skill_installations')
                db.execute('DROP TABLE skill_installations')
                db.execute('ALTER TABLE new_skill_installations RENAME TO skill_installations')
                if db.execute('PRAGMA foreign_key_check').fetchone():
                    raise StateConflict('技能版本关联异常，已取消升级')
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.execute('PRAGMA foreign_keys=ON')
    db.execute('CREATE INDEX IF NOT EXISTS skill_content_lookup ON skill_installations(skill_id,digest)')


class SkillLibrary:
    def __init__(self, store, install_root=None):
        self.store = store
        self._catalog_index = {}
        self.install_directory = InstallDirectory(install_root) if install_root is not None else None
        initialize_version_tables(store)
        with store.session() as db:
            db.executescript(f'''
                CREATE TABLE IF NOT EXISTS skill_library (
                    id TEXT PRIMARY KEY,
                    alias TEXT NOT NULL UNIQUE,
                    category TEXT NOT NULL CHECK(category IN ('builtin','external','personal')),
                    source_kind TEXT NOT NULL,
                    source_locator TEXT NOT NULL,
                    UNIQUE(source_kind, source_locator)
                );
                {_INSTALLATIONS}
                CREATE TABLE IF NOT EXISTS skill_install_sources (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    version TEXT NOT NULL REFERENCES skill_installations(version),
                    source TEXT NOT NULL,
                    acquired_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(version,source)
                );
                CREATE TABLE IF NOT EXISTS skill_package_releases (
                    candidate INTEGER PRIMARY KEY,
                    version TEXT NOT NULL UNIQUE REFERENCES skill_installations(version),
                    previous_version TEXT NOT NULL REFERENCES skill_installations(version),
                    project_digest TEXT NOT NULL,
                    evaluation INTEGER NOT NULL,
                    policy_revision INTEGER NOT NULL,
                    evidence TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS installed_skill_revision_policies (
                    project_digest TEXT NOT NULL,
                    skill_id TEXT NOT NULL REFERENCES skill_library(id),
                    enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
                    revision INTEGER NOT NULL,
                    PRIMARY KEY(project_digest,skill_id)
                );
                CREATE TABLE IF NOT EXISTS installed_skill_bindings (
                    project_digest TEXT NOT NULL,
                    skill_id TEXT NOT NULL REFERENCES skill_library(id),
                    version TEXT NOT NULL REFERENCES skill_installations(version),
                    PRIMARY KEY(project_digest,skill_id)
                );
                CREATE TABLE IF NOT EXISTS installed_skill_binding_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_digest TEXT NOT NULL,
                    skill_id TEXT NOT NULL,
                    previous_version TEXT,
                    version TEXT,
                    action TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS skill_acceptance_rules (
                    version TEXT PRIMARY KEY REFERENCES skill_installations(version),
                    source_path TEXT NOT NULL,
                    content BLOB NOT NULL,
                    digest TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS skill_product_versions (
                    alias TEXT PRIMARY KEY,
                    version TEXT NOT NULL REFERENCES skill_installations(version)
                );
                CREATE TABLE IF NOT EXISTS skill_installation_reviews (
                    version TEXT PRIMARY KEY REFERENCES skill_installations(version),
                    task_id INTEGER NOT NULL,
                    artifact_id INTEGER NOT NULL,
                    digest TEXT NOT NULL,
                    criteria TEXT NOT NULL,
                    note TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
            ''')
            columns = {row['name'] for row in db.execute('PRAGMA table_info(skill_library)')}
            if 'removed_at' not in columns:
                db.execute('ALTER TABLE skill_library ADD COLUMN removed_at TEXT')
            if 'local_default_version' not in columns:
                db.execute('ALTER TABLE skill_library ADD COLUMN local_default_version TEXT REFERENCES skill_installations(version)')
            columns = {row['name'] for row in db.execute('PRAGMA table_info(skill_installations)')}
            if 'listing_fallback' not in columns:
                db.execute('ALTER TABLE skill_installations ADD COLUMN listing_fallback TEXT')
            _migrate_rule_versions(db)
            if 'office_kind' not in columns:
                db.execute('ALTER TABLE skill_installations ADD COLUMN office_kind TEXT')
            if 'office_contract_revision' not in columns:
                db.execute('ALTER TABLE skill_installations ADD COLUMN office_contract_revision INTEGER NOT NULL DEFAULT 1')
            db.execute('UPDATE skill_installations SET office_contract_revision=2,office_kind=NULL WHERE office_contract_revision<2')
            db.execute('''INSERT OR IGNORE INTO skill_install_sources(version,source,acquired_at)
                          SELECT version,source,created_at FROM skill_installations''')
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='skill_package_files'").fetchone():
                self._migrate_installed_files(db)
        if self.install_directory is not None:
            self._migrate_repository_paths()
        self._migrate_personal_pairs()
        self._migrate_local_external_layout()

    def _migrate_repository_paths(self):
        # 历史来源已存入 skill_install_sources；只同步安装位置，包括已卸载的归档。
        shared = self.install_directory
        with shared.locked(), self.store.session() as db:
            locations = shared.migrate_repository_layout()
            for repository, namespace in locations.items():
                db.execute("""UPDATE skill_installations SET source=json_set(source,
                    '$.storage_namespace', ?, '$.install_path', ? || substr(json_extract(source,'$.install_path'), ?))
                    WHERE json_extract(source,'$.kind')='github' AND json_extract(source,'$.repository')=?
                      AND instr(json_extract(source,'$.install_path'), ?) = 1""",
                    (namespace, namespace, len(repository.replace('/', '--')) + 1,
                     repository, repository.replace('/', '--') + '/'))

    def _migrate_local_external_layout(self):
        """Move legacy local external installs into the shared managed layout.

        A local directory does not prove a GitHub owner/repository.  The
        migration therefore uses the explicit ``external-local`` namespace
        instead of inventing a repository identity.  Repository-backed
        installs continue to use their owner-repository namespace.
        """
        shared = self.install_directory
        if shared is None:
            return
        with shared.locked():
            with self.store.session() as db:
                rows = db.execute(f'''SELECT i.version,i.digest,l.alias,i.source
                    FROM skill_installations i JOIN skill_library l ON l.id=i.skill_id
                    WHERE l.category='external' AND l.removed_at IS NULL
                      AND json_extract(i.source,'$.kind')='local'
                      AND json_extract(i.source,'$.install_path') IS NULL
                      AND i.rowid=({_DEFAULT_INSTALLATION_ROW})''').fetchall()
            for row in rows:
                try:
                    package = self._disk_package(row['digest'])
                    source = json.loads(row['source'])
                    source['storage_namespace'] = 'external-local'

                    def register(_package, meta, version=row['version']):
                        persisted = source | {'install_path': meta['install_path'],
                                              'content_sha256': meta['content_sha256']}
                        with self.store.session() as db:
                            db.execute('BEGIN IMMEDIATE')
                            db.execute('UPDATE skill_installations SET source=? WHERE version=?',
                                       (json.dumps(persisted, ensure_ascii=False), version))
                        return persisted

                    shared.publish_local(source, package, alias=row['alias'], register=register)
                except (OSError, StateConflict, SkillFormatError, ValueError) as error:
                    raise StateConflict(f'无法迁移本地外部 Skill {row["alias"]}：{error}') from error

    def _migrate_personal_pairs(self):
        # 只处理升级前缺少规则的版本。以后发现快照缺失，拒绝使用而非重建。
        marker = "SELECT 1 FROM sqlite_master WHERE name='personal_pair_migration'"
        with self.store.session() as db:
            if db.execute(marker).fetchone():
                return
        shared = self.install_directory
        with ExitStack() as stack:
            if shared:
                stack.enter_context(shared.locked())
            with self.store.session() as db:
                db.execute('BEGIN IMMEDIATE')
                if db.execute(marker).fetchone():
                    return
                rows = db.execute(f"""SELECT i.version,i.digest,l.source_locator,l.removed_at,
                    i.rowid=({_DEFAULT_INSTALLATION_ROW}) AS active, json_extract(i.source,'$.imported_from') origin
                    FROM skill_installations i JOIN skill_library l ON l.id=i.skill_id
                    LEFT JOIN skill_acceptance_rules r ON r.version=i.version
                    WHERE l.category='personal' AND i.status='pending' AND r.version IS NULL
                      AND json_extract(i.source,'$.kind')!='rsi_candidate'""").fetchall()
                for row in rows:
                    folder = Path(row['source_locator'])
                    if (shared and row['active'] and not row['removed_at'] and folder.parent == shared.personal
                            and shared.personal_group() and not folder.is_symlink() and folder.is_dir()):
                        try:
                            if read_package(folder).digest != row['digest']:
                                continue
                            if shared.personal_rules(folder.name, row['digest']) is not None:
                                continue  # 共享目录另有规则，须重新同步后试用。
                            shared.register_personal(folder.name, row['digest'], DEFAULT_RULES,
                                                     lambda: None, source=row['origin'])
                        except (StateConflict, SkillFormatError, OSError):
                            continue
                    self._freeze_acceptance_rules(db, row['version'], 'pending', DEFAULT_RULES)
                db.execute('CREATE TABLE personal_pair_migration (version INTEGER PRIMARY KEY)')
                db.execute('INSERT INTO personal_pair_migration VALUES (1)')

    @staticmethod
    def _shared_locator(source):
        if source['kind'] == 'github':
            return ':'.join((source['repository'], source['path'], source['name']))
        if source['kind'] == 'local':
            return source.get('path') or source.get('install_path')
        return source['install_path']

    def _register_shared(self, package, source, alias=None):
        locator = self._shared_locator(source)
        name = source.get('name')
        if not isinstance(name, str) or not _SKILL_ALIAS.fullmatch(name):
            name = Path(source.get('path', '')).name or Path(source.get('install_path', '')).name
        if not isinstance(name, str) or not _SKILL_ALIAS.fullmatch(name):
            raise StateConflict('Skill 来源缺少有效名称')
        with self.store.session() as db:
            matches = db.execute('SELECT alias,source_kind,source_locator FROM skill_library').fetchall()
        identity = next((row for row in matches if (row['source_kind'], row['source_locator'])
                         == (source['kind'], locator)), None)
        occupied = {row['alias'] for row in matches} | {'skill-installer', 'find-skills'}
        if alias is None and identity is None:
            preferred = source.get('alias') or name
            if isinstance(preferred, str) and preferred not in occupied and _SKILL_ALIAS.fullmatch(preferred):
                alias = preferred
            else:
                repo = source.get('repository', '').replace('/', '--')
                owner = repo.split('--', 1)[0]
                suffix = sha256(locator.encode()).hexdigest()[:8]
                alternatives = (f'{owner}-{name}'[:100], f'{repo}-{name}'[:100], f'{name[:90]}-{suffix}')
                alias = next((value for value in alternatives if value not in occupied and _SKILL_ALIAS.fullmatch(value)), None)
                if alias is None:
                    raise StateConflict('无法分配唯一 Skill 别名，请指定别名')
        return self._register(package, source, locator, name, category='external', alias=alias)

    def _current_shared(self, *, listing=False, diagnostics=None):
        directory = self.install_directory
        if directory is None or not directory.root.exists():
            return {}
        with directory.locked():
            current, index = {}, {}
            for path in directory.paths():
                # 只缓存稳定目录的来源和版本，不持有包正文，也不缓存失败。
                stamp = directory.fingerprint(path) if listing else None
                cached = self._catalog_index.get(path) if listing else None
                if cached and stamp == cached[0]:
                    _, key, version = cached
                    index[path] = cached
                else:
                    entry = next(directory.entries((path,), diagnostics=diagnostics), None)
                    if not entry:
                        continue
                    _, package, source = entry
                    key = source['kind'], self._shared_locator(source)
                    try:
                        version = self._register_shared(package, source)['version']
                    except StateConflict as error:
                        if diagnostics is not None:
                            diagnostics[source['install_path']] = str(error)
                        continue
                    if stamp is not None and stamp == directory.fingerprint(path):
                        index[path] = (stamp, key, version)
                current[key] = version
            if listing:
                self._catalog_index = index
            return current

    def inspect_github(self, repository, ref='HEAD'):
        source, candidates, _, _ = github_skill(repository, ref=ref)
        return source | {'skills': candidates}

    def install_github(self, repository, skill, ref='HEAD', alias=None):
        if self.install_directory is None:
            raise StateConflict('请先配置用户级 Skill 安装目录')
        source, candidates, selected, package = github_skill(repository, skill=skill, ref=ref)
        with self.install_directory.locked():
            return self.install_directory.publish(source, candidates, selected, package,
                register=lambda package, source: self._register_shared(package, source, alias), alias=alias)

    def update_repository(self, repository, commit, versions):
        """只更新确认过的已安装项。下载不持目录锁，发布前重新核对全部目标。"""
        repository = repository_name(repository)
        directory = self.install_directory
        if not directory or not versions or len(set(versions)) != len(versions):
            raise StateConflict('请选择已安装仓库中不重复的版本')
        with self.store.session() as db:
            active = {row['version'] for row in self._default_versions(db)}
            if not active.issuperset(versions):
                raise StateConflict('仓库安装清单已变化，请刷新并核对目标版本')
            installed = [self._detail(db, version, identity_only=True) for version in versions]
        targets = []
        for item in installed:
            source = item['source']
            if (source.get('kind') != 'github' or source.get('repository') != repository
                    or not source.get('install_path') or item['category'] != 'external'):
                raise StateConflict('所选版本不属于该 GitHub 仓库')
            targets.append({'name': source['name'], 'path': source['path']})
        source, candidates, packages = github_updates(repository, commit, targets)
        results = []
        with directory.locked():
            with self.store.session() as db:
                if not {row['version'] for row in self._default_versions(db)}.issuperset(versions):
                    raise StateConflict('仓库安装清单已变化，请刷新并核对目标版本')
            paths = set(item['source']['install_path'] for item in installed)
            selected_paths = (path for path in directory.paths() if path.relative_to(directory.root).as_posix() in paths)
            current = {self._shared_locator(meta): package.digest for _, package, meta in directory.entries(selected_paths)
                       if meta.get('repository') == repository and meta.get('kind') == 'github'}
            if any(current.get(self._shared_locator(item['source'])) != item['digest'] for item in installed):
                raise StateConflict('仓库安装内容已变化，请重新核对更新版本')
            for item, (selected, package) in zip(installed, packages, strict=True):
                result = {'previous': item['version'], 'name': selected['name']}
                try:
                    metadata = source | {'license': package.document.metadata.get('license')}
                    updated = directory.publish(metadata, candidates, selected, package, register=self._register_shared)
                    result.update(version=updated['version'], changed=item['version'] != updated['version'])
                except (StateConflict, SkillFormatError) as error:
                    result.update(error=str(error))
                except OSError:
                    result.update(error='无法写入安装目录，请检查权限和可用空间')
                results.append(result)
        return {'repository': repository, 'commit': commit, 'items': results}

    def _visible_versions(self, items, current, *, pinned=False):
        if self.install_directory is None or not items:
            return items
        with self.store.session() as db:
            rows = {row['version']: (row['managed_kind'], row['source_locator']) for row in db.execute(
                "SELECT i.version,CASE WHEN l.source_kind='local' AND json_extract(i.source,'$.install_path') IS NULL "
                'THEN NULL ELSE l.source_kind END AS managed_kind,l.source_locator FROM skill_installations i JOIN skill_library l ON l.id=i.skill_id '
                'WHERE i.version IN (SELECT value FROM json_each(?))', (json.dumps([item['version'] for item in items]),))}
        return [item for item in items if (key := rows.get(item['version'])) is None
                or key[0] not in {'filesystem', 'github', 'local'}
                or key in current and (pinned or current[key] == item['version'])]

    def seed_product_builtins(self):
        """产品启动专用；来源及目录不由 API 请求提供。"""
        root = Path(__file__).parent / 'builtins'
        installed = []
        for alias in ('skill-installer', 'find-skills'):
            package = read_package(root / alias)
            source = {'kind': 'builtin', 'product': 'personal-ai', 'release': 'v1',
                      'content_sha256': package.digest, 'adapted': False}
            if alias == 'find-skills':
                files = {item.path: item for item in package.files}
                provenance = json.loads(files['provenance.json'].content)
                if (files['upstream/SKILL.md'].digest != provenance['upstream_sha256']
                        or files['LICENSE'].digest != provenance['license_sha256']):
                    raise StateConflict('内置 find-skills 的来源或许可快照哈希不匹配')
                source.update(provenance)
            installed.append(self._register(package, source, 'personal-ai/' + alias, alias,
                                             category='builtin', alias=alias))
        with self.store.session() as db:
            for item in installed:
                db.execute('INSERT OR REPLACE INTO skill_product_versions(alias,version) VALUES (?,?)',
                           (item['alias'], item['version']))
        return installed

    def product_versions(self):
        with self.store.session() as db:
            return [dict(row) for row in db.execute('SELECT alias,version FROM skill_product_versions ORDER BY alias')]

    def require_product_version(self, version):
        item = self.require_available(version)
        if item['category'] != 'builtin' or version not in {row['version'] for row in self.product_versions()}:
            raise StateConflict('该版本不是当前产品交付的内置 Skill')
        return self.trial_document(version)

    def uninstall(self, version):
        """移出可用安装库；保留版本、来源、验收和任务快照。"""
        return self._change_installation(version, restore=False)

    def restore(self, version):
        return self._change_installation(version, restore=True)

    def _change_installation(self, version, *, restore):
        item = self.detail(version)
        directory = self.install_directory if item['source'].get('install_path') else None
        shared = self.install_directory if item['category'] == 'personal' else None
        with ExitStack() as stack:
            if shared or directory:
                stack.enter_context((shared or directory).locked())
            operation = self._restore if restore else self._uninstall
            with self.store.session() as db:
                db.execute('BEGIN IMMEDIATE')
                return operation(db, version, directory, stack)

    def change_repository(self, repository, versions, *, restore):
        """按已核对的完整版本集合操作，目录锁覆盖数据库提交和文件回滚。"""
        repository = repository_name(repository)
        directory = self.install_directory
        if not directory or not versions:
            raise StateConflict('请选择已安装仓库及其版本。')
        with directory.locked(), ExitStack() as stack, self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            current = [r[0] for r in db.execute(f"""SELECT i.version FROM skill_library l
                JOIN skill_installations i ON i.rowid=({_DEFAULT_INSTALLATION_ROW})
                WHERE l.category='external' AND (l.removed_at IS NOT NULL)=?
                  AND json_extract(i.source,'$.repository')=? AND json_extract(i.source,'$.install_path') IS NOT NULL
                ORDER BY l.alias""", (restore, repository))]
            if sorted(current) != sorted(versions):
                raise StateConflict('仓库安装清单已变化，请刷新并核对全部目标版本。')
            operation = self._restore if restore else self._uninstall
            return [operation(db, version, directory, stack) for version in current]

    @contextmanager
    def _installation_move(self, db, item, directory, *, restore):
        alias = item['alias']
        previous = next((row['version'] for row in self._default_versions(db) if row['alias'] == alias), None)
        try:
            if directory:
                directory.archive(item['source'], restore=restore)
            try:
                yield
            except BaseException:
                if directory:
                    directory.archive(item['source'], restore=not restore)
                raise
        except BaseException:
            # 数据库已回滚，按操作前的版本恢复运行时命名链接。
            with self.store.session() as connection:
                self._sync_named_path(connection, alias, previous)
            raise

    def _move_pair(self, db, stack, item, *, restore):
        shared = self.install_directory
        if not shared or item['category'] != 'personal':
            return
        row = db.execute(f"""SELECT l.source_locator,i.digest,r.digest rules_digest
            FROM skill_library l JOIN skill_installations i ON i.rowid=({_DEFAULT_INSTALLATION_ROW})
            LEFT JOIN skill_acceptance_rules r ON r.version=i.version WHERE l.id=?""", (item['skill_id'],)).fetchone()
        if row and Path(row['source_locator']).parent == shared.personal:
            stack.enter_context(shared.move_personal(Path(row['source_locator']).name, item['skill_id'],
                row['digest'], row['rules_digest'], restore=restore))

    def _uninstall(self, db, version, directory, stack):
        item = self._detail(db, version)
        if item['source']['kind'] == 'rsi_candidate' and item['publication'] is None:
            raise StateConflict('RSI 试用候选须通过修订评测与发布流程，不能使用普通安装管理确认或修改')
        if item['category'] == 'builtin':
            raise StateConflict('产品内置 Skill 不可由普通管理入口卸载')
        if db.execute('SELECT 1 FROM installed_skill_bindings WHERE skill_id=?', (item['skill_id'],)).fetchone():
            raise StateConflict('Skill 仍有项目绑定，请明确停用相应项目后再卸载')
        if item['removed_at'] is None:
            self._move_pair(db, stack, item, restore=False)
            stack.enter_context(self._installation_move(db, item, directory, restore=False))
        changed = db.execute('UPDATE skill_library SET removed_at=CURRENT_TIMESTAMP WHERE id=? AND removed_at IS NULL',
                             (item['skill_id'],)).rowcount
        db.execute('''UPDATE installed_skill_revision_policies SET enabled=0,revision=revision+1
            WHERE skill_id=? AND enabled=1''', (item['skill_id'],))
        self._sync_named_path(db, item['alias'], None)
        return {'skill_id': item['skill_id'], 'removed': True, 'changed': bool(changed)}

    def _restore(self, db, version, directory, stack):
        """恢复卸载的身份及原验收状态，不恢复任何项目绑定。"""
        item = self._detail(db, version)
        if item['source']['kind'] == 'rsi_candidate' and item['publication'] is None:
            raise StateConflict('RSI 试用候选须通过修订评测与发布流程，不能使用普通安装管理确认或修改')
        if item['category'] == 'builtin':
            raise StateConflict('内置 Skill 由产品维护，不适用普通恢复入口')
        versions = db.execute('SELECT version,digest FROM skill_installations WHERE skill_id=?',
                              (item['skill_id'],)).fetchall()
        for installed in versions:
            self._snapshot(db, installed['version'], installed['digest'])
        if item['removed_at'] is not None:
            self._move_pair(db, stack, item, restore=True)
            stack.enter_context(self._installation_move(db, item, directory, restore=True))
        changed = db.execute('UPDATE skill_library SET removed_at=NULL WHERE id=? AND removed_at IS NOT NULL',
                             (item['skill_id'],)).rowcount
        self._sync_default_path(db, item['alias'])
        return self._with_named_path(self._detail(db, version)) | {'changed': bool(changed)}

    @staticmethod
    def _office_kind(package):
        marker = next((file.content for file in package.files if file.path == 'outpost-office-v1'), None)
        if marker is not None:
            try:
                kind = marker.decode('utf-8').strip()
            except UnicodeDecodeError:
                kind = ''
            if _SKILL_ALIAS.fullmatch(kind) and any(file.path == 'scripts/outpost.py' for file in package.files):
                return kind
        # 旧版第三方包可按描述声明支持的格式；这只决定沙箱类型，不签发权限。
        scripts = [f.path for f in package.files if f.path.startswith('scripts/') and f.path.endswith('.py')]
        if scripts:
            description = str(package.document.metadata.get('description', '')).lower()
            extensions = set(re.findall(r'\.[a-z0-9]+', description))
            if 'scripts/office/soffice.py' in scripts or extensions.intersection({'.pdf', *OFFICE_PACKAGES}):
                return 'office-script'
        return None

    def office_packages(self):
        """返回当前默认安装中声明了办公入口的 Skill 包。

        办公 Skill 是普通 Skill 的一个资源契约，不再有独立的来源目录或准备脚本。
        """
        with self.store.session() as db:
            rows = db.execute(f"""SELECT i.version,i.digest,l.alias
                FROM skill_installations i JOIN skill_library l ON l.id=i.skill_id
                WHERE l.removed_at IS NULL AND i.status IN ('pending','verified')
                  AND i.rowid=({_DEFAULT_INSTALLATION_ROW})""").fetchall()
        packages = {}
        for row in self._visible_versions(rows, self._current_shared()):
            try:
                package = self._disk_package(row['digest'])
            except (OSError, StateConflict):
                continue
            kind = self._office_kind(package)
            if kind:
                key = f"{kind}::{row['alias']}" if kind == 'office-script' else kind
                if key in packages:
                    key = f"{kind}::{row['alias']}"
                packages[key] = {'version': row['version'], 'digest': row['digest'], 'alias': row['alias']}
        return packages

    def is_office_skill(self, version):
        item = self.require_available(version)
        try:
            package = self._disk_package(item['digest'])
        except (OSError, StateConflict):
            return False
        return self._office_kind(package) is not None

    def require_available(self, version):
        item = self.detail(version)
        if item['removed_at'] is not None:
            raise StateConflict('Skill 已卸载；历史快照仅用于已有任务与追溯')
        if item.get('files_error'):
            raise StateConflict('Skill 不可用：冻结资源无法核验，请重新安装')
        if self.install_directory and (path := item['source'].get('install_path')):
            diagnostics = {}
            current = self._current_shared(diagnostics=diagnostics)
            if not self._visible_versions([item], current, pinned=True):
                reason = diagnostics.get(path, '未找到对应安装目录或来源已变化')
                raise StateConflict(f'Skill 不可用：{reason}，请恢复原版本或重新安装')
        return item

    def selection_error(self, name, version=None):
        """仅在选用失败时检查对应安装记录，不让失效项进入可调用列表。"""
        from .router import explicit_aliases
        with self.store.session() as db:
            rows = self._default_versions(db)
            known = {self._detail(db, row['version'], identity_only=True)['qualified_alias']: row['version']
                     for row in rows}
        matches = explicit_aliases(known, name)
        if len(matches) == 1:
            current = known[matches[0]]
            if version and version != current:
                return '所选 Skill 版本已变化，请重新选择以确认版本。'
            try:
                self.require_available(current)
            except StateConflict as error:
                return str(error)
            return 'Skill 不可用：当前目录或调用策略不允许直接使用，请检查项目绑定和调用设置。'
        return 'Skill 不可用：未找到唯一的安装记录，请输入 /skills 查看可用名称。'

    def bindings(self, project_key):
        digest = sha256(project_key.encode()).hexdigest()
        with self.store.session() as db:
            rows = [dict(row) for row in db.execute("""SELECT l.alias,l.id AS skill_id,b.version
                FROM installed_skill_bindings b JOIN skill_library l ON l.id=b.skill_id
                WHERE b.project_digest=? ORDER BY l.alias""", (digest,))]
            for item in rows:
                detail = self._detail(db, item['version'], identity_only=True)
                item['qualified_alias'] = detail['qualified_alias']
                item['storage_namespace'] = detail['storage_namespace']
            return rows

    def revision_policy(self, project_key, version, *, enabled=None, expected_revision=None):
        """项目与个人 Skill 身份的预授权；不启用 Skill，也不发布。"""
        digest = sha256(project_key.encode()).hexdigest()
        with self.store.session() as db:
            if enabled is not None:
                db.execute('BEGIN IMMEDIATE')
            item = self._detail(db, version)
            if item['category'] != 'personal':
                raise StateConflict('只有个人创建的 Skill 可以设置 RSI 预授权')
            row = db.execute('SELECT enabled,revision FROM installed_skill_revision_policies WHERE project_digest=? AND skill_id=?',
                             (digest, item['skill_id'])).fetchone()
            active, revision = (bool(row['enabled']), row['revision']) if row else (False, 0)
            if enabled is not None:
                if revision != expected_revision:
                    raise StateConflict('预授权已变化，请查询当前 revision 后再更新')
                if enabled and item['removed_at'] is not None:
                    raise StateConflict('Skill 已卸载，不能开启 RSI 预授权')
                revision += 1
                active = enabled
                db.execute('''INSERT INTO installed_skill_revision_policies VALUES (?,?,?,?)
                    ON CONFLICT(project_digest,skill_id) DO UPDATE SET enabled=excluded.enabled,revision=excluded.revision''',
                    (digest, item['skill_id'], active, revision))
            return {'project_digest': digest, 'skill_id': item['skill_id'], 'enabled': active,
                    'revision': revision, 'scope': 'presentation_only'}

    @staticmethod
    def _default_versions(db):
        return db.execute(f"""SELECT l.alias,i.version FROM skill_library l
                JOIN skill_installations i ON i.skill_id=l.id
                WHERE l.removed_at IS NULL AND l.category!='builtin'
                  AND i.rowid=({_DEFAULT_INSTALLATION_ROW})
                ORDER BY l.alias""").fetchall()

    def _excluding_invocation_flag(self, choices, field, blocked_value):
        if not choices:
            return []
        versions = [item['version'] for item in choices]
        with self.store.session() as db:
            rows = db.execute('''SELECT id, json_extract(metadata, ?) AS flag FROM skill_versions
                WHERE id IN (SELECT value FROM json_each(?))''', (f'$."{field}"', json.dumps(versions)))
            blocked = {row['id'] for row in rows if _invocation_flag(row['flag']) is blocked_value}
        return [item for item in choices if item['version'] not in blocked]

    def callable_versions(self, project_key=None):
        """普通安装的默认版本可显式选择；项目固定版本优先，RSI 候选不混入。"""
        current = self._current_shared(listing=True)
        with self.store.session() as db:
            rows = self._default_versions(db)
        choices = {}
        visible = self._visible_versions([dict(row) for row in rows], current)
        with self.store.session() as db:
            for row in visible:
                detail = self._detail(db, row['version'], identity_only=True)
                name = detail['qualified_alias']
                if name in choices:
                    raise StateConflict(f'Skill 调用名冲突：{name}，请为其中一个来源指定独立别名')
                choices[name] = row | {'qualified_alias': name, 'storage_namespace': detail['storage_namespace']}
        if project_key:
            for item in self._visible_versions(self.bindings(project_key), current, pinned=True):
                choices[item['qualified_alias']] = item | {'alias': item['alias']}
        return self._excluding_invocation_flag(list(choices.values()), 'user-invocable', False)

    def model_invocable_bindings(self, project_key):
        return self._excluding_invocation_flag(self._visible_versions(
            self.bindings(project_key), self._current_shared(), pinned=True), 'disable-model-invocation', True)

    def model_catalog(self, project_key):
        # All current installed external/personal versions are candidates for
        # automatic model discovery. Project bindings still pin a selected
        # version when a project explicitly uses one.
        bindings = self._excluding_invocation_flag(
            self.callable_versions(project_key), 'disable-model-invocation', True)
        versions = [item['version'] for item in bindings]
        metadata = self.invocation_metadata(versions)
        with self.store.session() as db:
            identities = {row['version']: row for row in db.execute('''
                SELECT i.version, i.digest, r.digest AS rules_digest, v.metadata,
                       CASE WHEN l.source_kind='local' THEN l.source_locator END AS source_path
                FROM skill_installations i JOIN skill_library l ON l.id=i.skill_id
                JOIN skill_versions v ON v.id=i.version
                LEFT JOIN skill_acceptance_rules r ON r.version=i.version
                WHERE i.version IN (SELECT value FROM json_each(?))
            ''', (json.dumps(versions),))}
        project_sources = any(item.get('project_source') and item.get('storage_alias') for item in metadata.values())
        roots, repository = self._project_roots(project_key) if project_sources else ((), None)
        name_root = (repository or roots[0]) if roots else None
        catalog = {}
        for item in bindings:
            alias, version = item.get('qualified_alias', item['alias']), item['version']
            identity = identities[version]
            invocation = metadata.get(version, {})
            description = invocation.get('description', '')
            if name_root is not None and invocation.get('project_source') and invocation.get('storage_alias'):
                path = Path(identity['source_path'])
                directory = path.parents[2]
                if directory != name_root and directory.is_relative_to(name_root):
                    _, source_repository = self._project_roots(str(directory), allow_missing=True)
                    scope = directory.relative_to(name_root).as_posix()
                    if source_repository == repository and all(
                            char.isprintable() and not char.isspace() and char not in '<>:'
                            for char in scope + path.name):
                        alias = f'{scope}:{path.name}'
                        description = f'适用目录 {scope}。{description}'
            catalog[alias] = {'version': version, 'digest': identity['digest'],
                              'rules_digest': identity['rules_digest'], 'description': description}
            fields = json.loads(identity['metadata'])
            if (_invocation_flag(fields.get('auto_use', True)) is not True or
                    invocation.get('project_source') and not item.get('skill_id')):
                del catalog[alias]
                continue
            catalog[alias].update(_invocation_metadata(fields))
            catalog[alias].update(project_bound=bool(item.get('skill_id')), category=invocation.get('category'),
                                  repository=invocation.get('repository'))
            if 'paths' in fields:
                catalog[alias]['paths'] = skill_path_patterns(fields['paths'])
        personal_names = {}
        personal_alternates = {}
        for alias, item in catalog.items():
            invocation = metadata.get(item['version'], {})
            name = invocation.get('invocation_alias')
            if invocation.get('personal_source') and name and _SKILL_ALIAS.fullmatch(name):
                personal_names[alias] = name
            if invocation.get('personal_source') and (alternate := invocation.get('alternate_alias')):
                personal_alternates.setdefault(alternate, []).append(item)
        claims = Counter(personal_names.values())
        claimed_names = claims.keys() | personal_alternates.keys()
        for name in sorted(claimed_names):
            if name in catalog and metadata[catalog[name]['version']].get('project_source'):
                project = catalog.pop(name)
                alternate = metadata[project['version']].get('alternate_alias')
                if alternate and alternate not in claimed_names:
                    catalog.setdefault(alternate, project)
                if name not in claims:
                    owners = personal_alternates.get(name, ())
                    if len(owners) > 1:
                        directory_owners = [item for item in owners
                                            if metadata[item['version']].get('directory_alias') == name]
                        if directory_owners:
                            owners = directory_owners
                    if len(owners) == 1:
                        catalog[name] = owners[0]
        unresolved = []
        for alias, name in personal_names.items():
            if claims[name] == 1 and name not in catalog:
                catalog[name] = catalog.pop(alias)
            else:
                unresolved.append(alias)
        for alias in unresolved:
            alternate = metadata[catalog[alias]['version']].get('alternate_alias')
            if alternate and alternate not in catalog and alternate not in claims:
                catalog[alternate] = catalog.pop(alias)
        for field in ('invocation_alias', 'directory_alias'):
            local_names = {}
            for alias, item in catalog.items():
                invocation = metadata[item['version']]
                if invocation.get('personal_source') or alias != invocation.get('storage_alias'):
                    continue
                if name := invocation.get(field):
                    local_names.setdefault(name, []).append(alias)
            for name, aliases in local_names.items():
                if len(aliases) == 1 and name not in catalog and name not in claimed_names:
                    catalog[name] = catalog.pop(aliases[0])
        for name, item in catalog.items():
            item.update(qualified_alias=name, available=True)
        return catalog

    def model_document(self, project_digest, version, *, require_bound=False):
        self.require_available(version)
        with self.store.session() as db:
            item = db.execute(f"""SELECT i.digest,l.category,v.metadata,b.version AS pinned,
                       i.rowid=({_DEFAULT_INSTALLATION_ROW}) AS current,
                       json_extract(i.source,'$.kind') AS kind,r.version AS published
                FROM skill_installations i JOIN skill_library l ON l.id=i.skill_id
                JOIN skill_versions v ON v.id=i.version
                LEFT JOIN installed_skill_bindings b ON b.skill_id=l.id AND b.project_digest=?
                LEFT JOIN skill_package_releases r ON r.version=i.version
                WHERE i.version=? AND l.removed_at IS NULL AND l.category!='builtin'
                  AND i.status IN ('pending','verified')""", (project_digest, version)).fetchone()
            if not item or (item['pinned'] != version and (require_bound or item['pinned'] or not item['current'])):
                raise StateConflict('Skill 绑定或可用版本已变化，请刷新后重试')
            fields = json.loads(item['metadata'])
            if (_invocation_flag(fields.get('disable-model-invocation')) is True
                    or _invocation_flag(fields.get('auto_use', True)) is not True
                    or item['kind'] == 'rsi_candidate' and not item['published']):
                raise StateConflict('当前项目未授权模型调用该 Skill 版本')
            return self._trial_document(db, version, item, include_resources=True)

    @staticmethod
    def _valid_discovery_name(name):
        return (name.isprintable() and name == name.strip()
                and '  ' not in name and '<' not in name and '>' not in name)

    def _discover_source_root(self, root, scope, *, parent_fd=None, issues=None):
        """读取受支持目录中的入口元数据，不登记、不执行、不授予权限。"""
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            descriptor = os.open(root.name if parent_fd is not None else root, directory_flags, dir_fd=parent_fd)
        except OSError:
            return []
        sources = []
        try:
            with self.store.session() as db:
                registrations = db.execute('SELECT alias, source_kind, source_locator FROM skill_library').fetchall()
            registered = {row['source_locator'] for row in registrations if row['source_kind'] == 'local'}
            occupied_aliases = {row['alias'] for row in registrations}
            for name in sorted(os.listdir(descriptor)):
                path = Path(root) / name
                if name.startswith('.') or str(path) in registered:
                    continue
                valid_name = self._valid_discovery_name(name)
                if not valid_name and issues is None:
                    continue
                try:
                    child = os.open(name, directory_flags, dir_fd=descriptor)
                    try:
                        if not valid_name:
                            mode = os.stat('SKILL.md', dir_fd=child, follow_symlinks=False).st_mode
                            if S_ISREG(mode):
                                issues['skill_directories_with_invalid_names'].append(str(path))
                            continue
                        entry = os.open('SKILL.md', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=child)
                        with os.fdopen(entry, 'rb') as stream:
                            if not S_ISREG(os.fstat(stream.fileno()).st_mode):
                                continue
                            content = stream.read(64 * 1024 + 1)
                    finally:
                        os.close(child)
                    if len(content) > 64 * 1024:
                        continue
                    document = parse(content.decode('utf-8'))
                except SkillFormatError:
                    if issues is not None:
                        issues['skill_entries_with_invalid_metadata'].append(str(path / 'SKILL.md'))
                    continue
                except (OSError, UnicodeError):
                    continue
                if not document.markdown.strip():
                    continue
                declared_name = document.metadata.get('name')
                if issues is not None:
                    if isinstance(declared_name, str) and not self._valid_discovery_name(declared_name):
                        issues['skill_entries_with_invalid_declared_names'].append(str(path / 'SKILL.md'))
                    continue
                item = {'alias': name, 'scope': scope, 'directory': str(path),
                        'entry_sha256': sha256(content).hexdigest()}
                if isinstance(declared_name, str) and _SKILL_ALIAS.fullmatch(declared_name):
                    if declared_name != name:
                        item['alias'] = declared_name
                        if _SKILL_ALIAS.fullmatch(name):
                            item['alternate_alias'] = name
                            item['directory_alias'] = name
                elif 'name' in document.metadata and _SKILL_ALIAS.fullmatch(name):
                    item['install_alias'] = name
                if _invocation_flag(document.metadata.get('user-invocable')) is False:
                    item['user_invocable'] = False
                item.update(_invocation_metadata(document.metadata, document.markdown))
                sources.append(item)
        finally:
            os.close(descriptor)
        directory_commands = {Path(item['directory']).name for item in sources if item.get('user_invocable', True)}
        for item in sources:
            if item.get('user_invocable', True) and item['alias'] in directory_commands:
                if directory_name := item.pop('alternate_alias', None):
                    item['alias'] = directory_name
                    item['install_alias'] = directory_name
            if item.get('install_alias', item['alias']) in occupied_aliases:
                directory_name = Path(item['directory']).name
                if _SKILL_ALIAS.fullmatch(directory_name) and directory_name not in occupied_aliases:
                    item['install_alias'] = directory_name
                elif _SKILL_ALIAS.fullmatch(item['alias']):
                    item['install_alias'] = 'local-' + sha256(os.fsencode(item['directory'])).hexdigest()
        return sources

    def _discover_config_sources(self, config, scope, *, issues=None):
        try:
            descriptor = os.open(config, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return []
        try:
            return self._discover_source_root(config / 'skills', scope, parent_fd=descriptor,
                                              issues=issues)
        finally:
            os.close(descriptor)

    def discover_local_sources(self, *, issues=None):
        """列出用户级和状态目录中的待导入来源。"""
        root = Path(self.store.path).resolve().parent / 'skill-sources'
        sources = self._discover_source_root(root, 'local-source', issues=issues)
        personal_root = Path.home() / '.personal-ai'
        personal = ([] if self.install_directory and self.install_directory.root == personal_root / 'skills' else
                    self._discover_config_sources(personal_root, 'local-source', issues=issues))
        shared = self.install_directory or InstallDirectory(personal_root / 'skills')
        if shared.personal_group():
            grouped = self._discover_source_root(shared.personal, 'local-source', issues=issues)
            for item in grouped:
                item['category'] = 'personal'
                # A fork keeps the upstream SKILL.md intact. Its directory owns the new alias.
                name = Path(item['directory']).name
                if _SKILL_ALIAS.fullmatch(name) and name != item['alias']:
                    item['alias'] = name
                    item.pop('alternate_alias', None)
                    item.pop('directory_alias', None)
            personal.extend(grouped)
        if personal:
            with self.store.session() as db:
                rows = db.execute('''SELECT alias, source_locator FROM skill_library
                    WHERE source_kind='local' AND alias IN (SELECT value FROM json_each(?))''',
                    (json.dumps([item['alias'] for item in personal]),)).fetchall()
            project_aliases = {row['alias'] for row in rows
                               if Path(row['source_locator']).parent.parts[-2:] == ('.claude', 'skills')}
            for item in personal:
                item['personal_source'] = True
                if item['alias'] in project_aliases:
                    item['install_alias'] = 'personal-' + sha256(os.fsencode(item['directory'])).hexdigest()
            sources.extend(personal)
        return sources

    @staticmethod
    def _project_roots(project_key, *, allow_missing=False):
        if not project_key or not Path(project_key).is_absolute():
            return (), None
        try:
            current = Path(project_key).resolve(strict=not allow_missing)
        except (OSError, RuntimeError, ValueError):
            return (), None
        if not current.is_dir() and (not allow_missing or current.exists()):
            return (), None
        roots = []
        for candidate in (current, *current.parents):
            roots.append(candidate)
            if is_git_marker(candidate / '.git'):
                return roots, candidate
        return (current,), None

    @staticmethod
    def _worktree_skill_root(repository):
        marker = repository / '.git'
        config = repository / '.claude'
        if marker.is_symlink() or not marker.is_file() or config.is_symlink():
            return repository
        try:
            (config / 'skills').lstat()
        except FileNotFoundError:
            pass
        except OSError:
            return repository
        else:
            return repository
        main, linked = git_worktrees(repository)
        return main if main is not None and repository in linked else repository

    def _visible_project_configs(self, roots, repository_root, seen_directories):
        project = roots[0]
        visible_roots = dict.fromkeys(reversed(roots))
        for relative_directory in seen_directories:
            directory = project / relative_directory
            discovered_roots, repository = self._project_roots(str(directory))
            if (discovered_roots and discovered_roots[0] == directory
                    and repository == repository_root and directory.is_relative_to(project)):
                visible_roots.setdefault(directory, None)

        for root in visible_roots:
            discovery_root = self._worktree_skill_root(root) if root == repository_root else root
            yield root, discovery_root / '.claude'

    def skill_discovery_diagnostics(self, project_key=None, *, seen_directories=()):
        issues = {'skill_directories_with_invalid_names': [],
                  'skill_entries_with_invalid_declared_names': [],
                  'skill_entries_with_invalid_metadata': []}
        if self.install_directory:
            with self.install_directory.locked():
                pending = [path.name for path in self.install_directory.paths()
                           if path.parent == self.install_directory.root and (path / 'SKILL.md').is_file()]
                if pending:
                    issues['skill_sources_pending_confirmation'] = pending
        self.discover_local_sources(issues=issues)
        roots, repository_root = self._project_roots(project_key)
        if roots:
            for _, config in self._visible_project_configs(roots, repository_root, seen_directories):
                self._discover_config_sources(config, 'project-source', issues=issues)
        return {key: list(dict.fromkeys(paths)) for key, paths in issues.items()}

    def discover_project_sources(self, project_key, *, installed_choices=(), other_sources=(), seen_directories=()):
        """解析仓库根和各级子目录的 Skill 调用名。"""
        roots, repository_root = self._project_roots(project_key)
        if not roots:
            return []

        with self.store.session() as db:
            installed = [(Path(row['source_locator']), row['version'], row['alias'], row['declared_name'])
                         for row in db.execute('''
                SELECT l.source_locator, i.version, l.alias,
                       CASE WHEN json_type(v.metadata, '$.name')='text'
                            THEN json_extract(v.metadata, '$.name') END AS declared_name
                FROM skill_library l JOIN skill_installations i ON i.skill_id=l.id
                JOIN skill_versions v ON v.id=i.version
                WHERE l.source_kind='local' AND i.version IN (SELECT value FROM json_each(?))
            ''', (json.dumps([item['version'] for item in installed_choices if item.get('scope') == 'installed']),))]
        occupied = {item['alias']: item['version'] for item in installed_choices}
        for item in other_sources:
            if item.get('user_invocable', True):
                occupied.setdefault(item['alias'], None)
                if alternate := item.get('alternate_alias'):
                    occupied.setdefault(alternate, None)

        sources = []
        name_root = repository_root or roots[0]
        for root, config in self._visible_project_configs(roots, repository_root, seen_directories):
            skill_root = config / 'skills'
            relative = root.relative_to(name_root).as_posix() if root != name_root else ''
            qualifier = relative if all(c.isprintable() and not c.isspace() for c in relative) else ''
            entries = []
            for path, version, alias, declared in installed:
                if path.parent != skill_root:
                    continue
                install_alias = 'project-' + sha256(os.fsencode(path)).hexdigest()
                name = declared if declared and _SKILL_ALIAS.fullmatch(declared) else path.name
                if relative:
                    if alias != install_alias:
                        name = alias
                    entries.append((path.name, {'alias': name, 'version': version, 'scope': 'installed'}))
                else:
                    occupied.setdefault(path.name, version)
                    if alias == path.name and declared and _SKILL_ALIAS.fullmatch(declared):
                        occupied.setdefault(declared, version)
            entries.extend((Path(item['directory']).name, item) for item in
                           self._discover_config_sources(config, 'project-source'))
            for directory_name, item in entries:
                if not item.get('user_invocable', True):
                    sources.append(item)
                    continue
                name = item['alias']
                version = item.get('version')
                if relative and version is None:
                    item['install_alias'] = 'project-' + sha256(os.fsencode(item['directory'])).hexdigest()
                if qualifier:
                    qualified = f'{qualifier}:{directory_name}'
                    collision = any(candidate in occupied and (version is None or occupied[candidate] != version)
                                    for candidate in (name, directory_name))
                    if collision:
                        if version is None:
                            item['invocation_alias'] = qualified
                        else:
                            item['alias'] = qualified
                        item.pop('alternate_alias', None)
                    else:
                        item['qualified_alias'] = qualified
                        if directory_name != name and _SKILL_ALIAS.fullmatch(directory_name):
                            item['alternate_alias'] = directory_name
                if not qualifier or 'qualified_alias' in item:
                    if relative and not qualifier:
                        names = [candidate for candidate in dict.fromkeys((name, directory_name))
                                 if _SKILL_ALIAS.fullmatch(candidate) and (candidate not in occupied or
                                     version is not None and occupied[candidate] == version)]
                        if not names:
                            continue
                        item['alias'] = names[0]
                        item.pop('alternate_alias', None)
                        if len(names) == 2:
                            item['alternate_alias'] = names[1]
                        for candidate in names:
                            occupied.setdefault(candidate, version)
                    else:
                        occupied.setdefault(name, version)
                        occupied.setdefault(directory_name, version)
                sources.append(item)
        return sources

    @staticmethod
    def _local_entry_digest(source):
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        descriptor = os.open(source.anchor, flags)
        try:
            for part in source.parts[1:]:
                child = os.open(part, flags, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
            entry = os.open('SKILL.md', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
            with os.fdopen(entry, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if not S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
                    return None
                content = stream.read(MAX_FILE_BYTES + 1)
                return sha256(content).hexdigest() if len(content) <= MAX_FILE_BYTES else None
        finally:
            os.close(descriptor)

    def source_entry_updates(self, versions):
        if not versions:
            return {}
        with self.store.session() as db:
            rows = db.execute(f'''SELECT selected.version, l.source_locator, l.category, current.digest,
                    r.source_path, r.digest AS rules_digest
                FROM skill_installations selected JOIN skill_library l ON l.id=selected.skill_id
                JOIN skill_installations current ON current.rowid=({_DEFAULT_INSTALLATION_ROW})
                LEFT JOIN skill_acceptance_rules r ON r.version=current.version
                WHERE l.removed_at IS NULL AND l.source_kind='local'
                  AND selected.version IN (SELECT value FROM json_each(?))''', (json.dumps(versions),)).fetchall()
        updates = {}
        for row in rows:
            source = Path(row['source_locator'])
            try:
                observed = self._local_entry_digest(source)
                if observed is None:
                    continue
                package = self._disk_package(row['digest'])
                registered = next(file.digest for file in package.files if file.path == 'SKILL.md')
            except (OSError, StateConflict):
                continue
            update = {'directory': str(source), 'personal': row['category'] == 'personal'}
            if row['source_path'] and update['personal']:
                try:
                    current = self._current_rules(source, row['digest'], row['source_path'], row['rules_digest'])
                    if not current:
                        update['rules_unavailable'] = True
                    elif current[2] != row['rules_digest']:
                        update['rules_changed'] = True
                except StateConflict:
                    update['rules_unavailable'] = True
            if observed != registered or update.get('rules_changed') or update.get('rules_unavailable'):
                updates[row['version']] = update
        return updates

    def invocation_metadata(self, versions):
        if not versions:
            return {}
        with self.store.session() as db:
            rows = db.execute('''SELECT v.id,i.digest,i.listing_fallback,i.office_kind,l.alias,
                    json_extract(i.source, '$.install_path') AS install_path,
                    json_extract(i.source, '$.storage_namespace') AS storage_namespace,
                    json_extract(i.source, '$.name') AS source_name,
                    json_extract(i.source, '$.alias') AS source_alias,
                    l.source_kind, l.category, json_extract(i.source, '$.repository') AS repository,
                    CASE WHEN l.source_kind='local' THEN l.source_locator END AS local_source,
                    CASE WHEN json_type(metadata, '$.name')='text'
                         THEN json_extract(metadata, '$.name') END AS declared_name,
                    CASE WHEN i.version IS NULL THEN v.markdown ELSE '' END AS markdown,
                    CASE WHEN json_type(metadata, '$.description')='text'
                         THEN json_extract(metadata, '$.description') END AS description,
                    CASE WHEN json_type(metadata, '$.when_to_use')='text'
                         THEN json_extract(metadata, '$.when_to_use') END AS when_to_use,
                    CASE WHEN json_type(metadata, '$.argument-hint')='text'
                         THEN json_extract(metadata, '$.argument-hint') END AS "argument-hint"
                FROM skill_versions v LEFT JOIN skill_installations i ON i.version=v.id
                LEFT JOIN skill_library l ON l.id=i.skill_id
                WHERE v.id IN (SELECT value FROM json_each(?))''', (json.dumps(versions),)).fetchall()
        result = {}
        backfill = []
        office_index = []
        for row in rows:
            markdown = row['markdown']
            if row['digest'] and not (row['description'] or '').strip():
                markdown = row['listing_fallback']
                if markdown is None:
                    try:
                        document = self._disk_package(row['digest']).document
                    except StateConflict:
                        # Leave the cache empty so a restored snapshot can be read later.
                        markdown = ''
                    else:
                        markdown = _first_skill_line(document.markdown)
                        backfill.append((markdown, row['id']))
            item = _invocation_metadata(dict(row), markdown)
            if row['category']:
                item['category'] = row['category']
            if row['repository']:
                item['repository'] = row['repository']
            item['storage_namespace'] = (row['storage_namespace']
                                         or repository_namespace(row['repository']))
            item['qualified_alias'] = qualified_alias(
                row['alias'], row['category'] or 'external',
                {'repository': row['repository'], 'storage_namespace': item['storage_namespace'],
                 'kind': row['source_kind'], 'name': row['source_name'], 'alias': row['source_alias'],
                 'install_path': row['install_path']},
            )
            if row['install_path']:
                item['install_source'] = row['install_path'] + '/SKILL.md'
                if row['source_kind'] == 'filesystem':
                    item['install_source'] += '（来源未知）'
            if row['local_source'] and row['alias'] == 'project-' + sha256(os.fsencode(row['local_source'])).hexdigest():
                item['storage_alias'] = row['alias']
            if row['digest']:
                office_kind = row['office_kind']
                if office_kind is None:
                    try:
                        office_kind = self._office_kind(self._disk_package(row['digest'])) or ''
                    except (OSError, StateConflict):
                        pass
                    else:
                        office_index.append((office_kind, row['id']))
                if office_kind:
                    item['office_capable'] = True
                    item['office_kind'] = office_kind
            if row['local_source']:
                source = Path(row['local_source'])
                if row['category'] == 'personal' or source.parent == Path.home().resolve() / '.personal-ai' / 'skills':
                    item['personal_source'] = True
                elif source.parent.parts[-2:] == ('.claude', 'skills'):
                    item['project_source'] = True
                directory_name = source.name
                declared_name = row['declared_name']
                alias = row['alias']
                path_hash = sha256(os.fsencode(source)).hexdigest()
                if alias == 'local-' + path_hash or (item.get('personal_source') and alias == 'personal-' + path_hash):
                    item['storage_alias'] = alias
                    alias = declared_name if declared_name and _SKILL_ALIAS.fullmatch(declared_name) else directory_name
                    if _SKILL_ALIAS.fullmatch(alias):
                        item['invocation_alias'] = alias
                alternate = declared_name if alias == directory_name else directory_name
                if item.get('project_source') and item.get('storage_alias', '').startswith('project-') and alias != declared_name:
                    alternate = None
                if alternate and alternate != alias and _SKILL_ALIAS.fullmatch(alternate):
                    item['alternate_alias'] = alternate
                    if alternate == directory_name:
                        item['directory_alias'] = directory_name
            result[row['id']] = item
        if backfill or office_index:
            with self.store.session() as db:
                db.executemany('UPDATE skill_installations SET office_kind=? WHERE version=? AND office_kind IS NULL',
                               office_index)
                db.executemany('UPDATE skill_installations SET listing_fallback=? WHERE version=? AND listing_fallback IS NULL',
                               backfill)
        return result

    def require_callable(self, version, project_key=None):
        item = self.require_available(version)
        if _invocation_flag(item['metadata'].get('user-invocable')) is False:
            raise StateConflict('该 Skill 已关闭用户直接调用')
        if item['category'] == 'builtin':
            return self.require_product_version(version)
        if item['source']['kind'] == 'rsi_candidate':
            if item['publication'] is None:
                raise StateConflict('RSI 候选须显式试用，不能绕过审查发布直接使用')
            return self.require_binding(project_key, version)
        return self.trial_document(version)

    def require_binding(self, project_key, version):
        if not project_key or version not in {row['version'] for row in self.bindings(project_key)}:
            raise StateConflict('当前项目未启用该安装 Skill 版本')
        item = self.require_available(version)
        if item['source']['kind'] == 'rsi_candidate' and item['publication'] is None:
            raise StateConflict('RSI 候选尚未发布')
        return self.trial_document(version)

    def bind(self, project_key, version, *, expected_version=None):
        digest = sha256(project_key.encode()).hexdigest()
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            item = self._detail(db, version)
            if item['removed_at'] is not None:
                raise StateConflict('Skill 已卸载，不能建立新绑定')
            if item['publication'] is not None:
                raise StateConflict('RSI 发布版本只能通过原项目发布或回滚入口切换，不能普通绑定到其他项目')
            if (item['category'] == 'builtin' or item['status'] not in ('pending', 'verified')
                    or item['source']['kind'] == 'rsi_candidate'):
                raise StateConflict('只能绑定可用的普通外部或个人安装版本；RSI 候选须走发布流程')
            self._snapshot(db, version, item['digest'])
            current = db.execute('SELECT version FROM installed_skill_bindings WHERE project_digest=? AND skill_id=?',
                                 (digest, item['skill_id'])).fetchone()
            previous = current['version'] if current else None
            if previous == version:
                return {'project_digest': digest, 'version': version, 'changed': False}
            if previous != expected_version:
                raise StateConflict('项目当前版本已变化，请查询后明确要切换的原版本')
            db.execute('INSERT OR REPLACE INTO installed_skill_bindings VALUES (?,?,?)', (digest, item['skill_id'], version))
            db.execute("""INSERT INTO installed_skill_binding_history
                (project_digest,skill_id,previous_version,version,action) VALUES (?,?,?,?,?)""",
                (digest, item['skill_id'], previous, version, 'bind'))
            return {'project_digest': digest, 'version': version, 'changed': True}

    def rollback_binding(self, project_key, version, *, expected_version):
        digest = sha256(project_key.encode()).hexdigest()
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            target = self._detail(db, version)
            if (target['category'] == 'builtin' or target['removed_at'] is not None
                    or target['status'] not in ('pending', 'verified')
                    or (target['source']['kind'] == 'rsi_candidate' and target['publication'] is None)):
                raise StateConflict('只能回退到可用的外部或个人版本，RSI 候选须已发布')
            prior = db.execute("""SELECT 1 FROM installed_skill_binding_history
                WHERE project_digest=? AND skill_id=? AND version=? AND action IN ('bind','rollback','publish')""",
                (digest, target['skill_id'], version)).fetchone()
            if prior is None:
                raise StateConflict('目标版本从未在该项目启用，不能作为回退目标')
            current = db.execute('SELECT version FROM installed_skill_bindings WHERE project_digest=? AND skill_id=?',
                                 (digest, target['skill_id'])).fetchone()
            actual = current['version'] if current else None
            if actual != expected_version:
                raise StateConflict('项目当前版本已变化，请查询后重新确认回退')
            self._snapshot(db, version, target['digest'])
            if actual == version:
                return {'version': version, 'changed': False}
            db.execute('INSERT OR REPLACE INTO installed_skill_bindings VALUES (?,?,?)', (digest, target['skill_id'], version))
            db.execute("""INSERT INTO installed_skill_binding_history
                (project_digest,skill_id,previous_version,version,action) VALUES (?,?,?,?,?)""",
                (digest, target['skill_id'], actual, version, 'rollback'))
            return {'version': version, 'changed': True}

    def unbind(self, project_key, version):
        digest = sha256(project_key.encode()).hexdigest()
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            item = self._detail(db, version)
            current = db.execute('SELECT version FROM installed_skill_bindings WHERE project_digest=? AND skill_id=?',
                                 (digest, item['skill_id'])).fetchone()
            if current and current['version'] != version:
                raise StateConflict('项目当前版本已变化，不能停用其他版本')
            revoked = db.execute('''UPDATE installed_skill_revision_policies SET enabled=0,revision=revision+1
                WHERE project_digest=? AND skill_id=? AND enabled=1''', (digest, item['skill_id'])).rowcount
            if not current:
                return {'changed': bool(revoked)}
            db.execute('DELETE FROM installed_skill_bindings WHERE project_digest=? AND skill_id=?', (digest, item['skill_id']))
            db.execute("""INSERT INTO installed_skill_binding_history
                (project_digest,skill_id,previous_version,version,action) VALUES (?,?,?,?,?)""",
                (digest, item['skill_id'], version, None, 'unbind'))
            return {'changed': True}

    @staticmethod
    def _read_acceptance_rules(path):
        path = Path(path).expanduser().absolute()
        try:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as stream:
                if not S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError('需要普通文件')
                content = stream.read(1024 * 1024 + 1)
            if len(content) > 1024 * 1024 or not content.decode('utf-8').strip():
                raise ValueError('规则为空或超过限制')
        except (OSError, ValueError) as error:
            raise StateConflict('验收规则必须为非空 UTF-8 文件，最大 1 MiB') from error
        return str(path), content, sha256(content).hexdigest()

    @staticmethod
    def _freeze_acceptance_rules(db, version, status, rules):
        previous = db.execute('SELECT digest FROM skill_acceptance_rules WHERE version=?', (version,)).fetchone()
        if previous:
            if previous['digest'] != rules[2]:
                raise StateConflict('冻结验收规则不可覆盖；标准变更须单独确认并重新评测')
        elif status != 'pending':
            raise StateConflict('只可为待验个人版本登记规则')
        else:
            db.execute('INSERT INTO skill_acceptance_rules(version,source_path,content,digest) VALUES (?,?,?,?)',
                       (version, *rules))

    def attach_acceptance_rules(self, version, path):
        rules = self._read_acceptance_rules(path)
        shared = self.install_directory
        if shared:
            with shared.locked():
                item = self.detail(version)
                source = item['source']
                folder = Path(source.get('path', ''))
                if item['category'] == 'personal' and folder.parent == shared.personal:
                    with self.store.session() as db:
                        current = db.execute('SELECT local_default_version FROM skill_library WHERE id=?',
                                             (item['skill_id'],)).fetchone()[0]
                    if current != version or read_package(folder).digest != item['digest']:
                        raise StateConflict('请为当前个人技能版本指定验收规则。')
                    if (item['acceptance_rules'] or {}).get('source_path') == AUTO:
                        shared._verify_pair(folder.name, folder, item['digest'], DEFAULT_RULES[2])
                        return shared.register_personal(folder.name, item['digest'], rules,
                            lambda: self._attach_rules(version, rules), source=source.get('imported_from'))
        return self._attach_rules(version, rules)

    def _attach_rules(self, version, rules):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            item = self._detail(db, version)
            if item['category'] != 'personal':
                raise StateConflict('此入口仅维护个人 Skill 的版本验收规则')
            if item['removed_at'] or item['source']['kind'] == 'rsi_candidate':
                raise StateConflict('已卸载技能或修订候选不可单独修改规则')
            if (item['acceptance_rules'] or {}).get('source_path') == AUTO:
                used = db.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_tasks'").fetchone() and db.execute(
                    'SELECT 1 FROM runtime_tasks WHERE skill_version=?', (version,)).fetchone()
                if used or item['status'] != 'pending' or item['project_bindings']:
                    raise StateConflict('此版本已使用，请带新规则重新安装为待验版本。')
                db.execute('DELETE FROM skill_acceptance_rules WHERE version=?', (version,))
            self._freeze_acceptance_rules(db, version, item['status'], rules)
            return self._detail(db, version)

    def confirm_trial(self, version, *, task_id, artifact_id, note):
        """用户明确确认原样安装版本的试用，不用于 RSI 发布或项目替换。"""
        if not note.strip():
            raise StateConflict('请记录对预先通过标准的核对结论')
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            item = self._detail(db, version)
            if item['source']['kind'] == 'rsi_candidate':
                raise StateConflict('RSI 试用候选须通过修订评测与发布流程，不能使用普通安装管理确认或修改')
            if item['category'] == 'builtin':
                raise StateConflict('内置 Skill 由产品发布维护，不通过普通安装确认入口发布')
            previous = db.execute('SELECT * FROM skill_installation_reviews WHERE version=?', (version,)).fetchone()
            if previous:
                if (previous['task_id'], previous['artifact_id'], previous['note']) != (task_id, artifact_id, note):
                    raise StateConflict('版本已确认，不能覆盖原验收记录')
                return self._detail(db, version)
            if item['status'] != 'pending':
                raise StateConflict('仅可确认待验安装版本')
            if item['category'] == 'personal' and item['acceptance_rules'] is None:
                raise StateConflict('个人 Skill 须先登记该版本的冻结验收规则')
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runtime_tasks'").fetchone():
                raise StateConflict('尚无正式 Runtime 试用记录')
            task = db.execute("""SELECT t.id FROM runtime_tasks t
                JOIN runtime_artifacts a ON a.task_id=t.id
                JOIN runtime_sessions s ON s.id=a.session_id
                WHERE t.id=? AND a.id=? AND t.status='completed' AND s.status='completed'
                AND t.mode='interactive' AND t.skill_scope='installed' AND t.skill_version=?
                AND a.skill_version=? AND a.kind='runtime_response'
                AND a.id=(SELECT max(id) FROM runtime_artifacts WHERE task_id=t.id AND kind='runtime_response')
                AND EXISTS (SELECT 1 FROM runtime_model_calls c WHERE c.session_id=a.session_id AND c.status='completed')""",
                (task_id, artifact_id, version, version)).fetchone()
            grant = db.execute("""SELECT detail FROM runtime_events WHERE task_id=?
                AND type='skill_trial_authorized' AND json_extract(detail,'$.version')=?
                AND json_extract(detail,'$.digest')=? ORDER BY id LIMIT 1""",
                (task_id, version, item['digest'])).fetchone()
            accepted = db.execute("""SELECT 1 FROM runtime_events WHERE task_id=? AND type='artifact_accepted'
                AND json_extract(detail,'$.artifact_id')=?""", (task_id, artifact_id)).fetchone()
            if not task or not grant or not accepted:
                raise StateConflict('需要同一固定版本的已完成正式试用及用户已接受的产物')
            self._snapshot(db, version, item['digest'])
            authorization = json.loads(grant['detail'])
            if item['category'] == 'personal' and authorization.get('rules_digest') != item['acceptance_rules']['digest']:
                raise StateConflict('试用未冻结当前验收规则，需按该规则重新试用')
            criteria = authorization['criteria']
            db.execute("""INSERT INTO skill_installation_reviews(version,task_id,artifact_id,digest,criteria,note)
                VALUES (?,?,?,?,?,?)""", (version, task_id, artifact_id, item['digest'], criteria, note))
            db.execute("UPDATE skill_installations SET status='verified' WHERE version=?", (version,))
            return self._detail(db, version)

    @staticmethod
    def is_current_local(db, version):
        return db.execute("SELECT 1 FROM skill_library WHERE local_default_version=? AND source_kind='local'",
                          (version,)).fetchone() is not None

    @staticmethod
    def require_trial_rules(db, version, parent):
        if not db.execute("""SELECT 1 FROM skill_acceptance_rules trial JOIN skill_acceptance_rules original
                ON original.version=? AND original.digest=trial.digest AND original.content=trial.content
                AND original.source_path=trial.source_path WHERE trial.version=?""", (parent, version)).fetchone():
            raise StateConflict('试用版验收规则与本轮标准不一致，已暂停。请重新核对。')

    def _current_rules(self, folder, package, path, expected):
        shared = self.install_directory
        if shared and folder.parent == shared.personal:
            snapshot = shared.personal_rules(folder.name, package)
            if not snapshot or snapshot[2] != expected or path in (AUTO, str(shared.rule_file(folder.name))):
                return snapshot
            if snapshot[0] == AUTO:
                raise StateConflict('规则来源已变化，请重新同步。')
        return DEFAULT_RULES if path == AUTO else self._read_acceptance_rules(path)

    def check_rule_source(self, db, version):
        row = db.execute("""SELECT r.source_path,r.digest,l.alias,l.source_locator,local.digest package,
            current.digest current_rules FROM skill_installations i JOIN skill_library l ON l.id=i.skill_id
            JOIN skill_acceptance_rules r ON r.version=i.version
            LEFT JOIN skill_installations local ON local.version=l.local_default_version
            LEFT JOIN skill_acceptance_rules current ON current.version=l.local_default_version
            WHERE i.version=?""", (version,)).fetchone()
        if not row:
            raise StateConflict('缺少验收规则，请重新同步技能。')
        try:
            current = self._current_rules(Path(row['source_locator']), row['package'], row['source_path'], row['digest'])
        except StateConflict as error:
            raise StateConflict('无法核对原验收规则，已暂停改进。请检查规则文件并重新同步技能。') from error
        if not current or row['digest'] != current[2] or row['current_rules'] not in (None,row['digest']):
            raise StateConflict('验收规则已更新，已暂停旧方案。请同步技能和规则，用新版本重新试用后再提交反馈。')

    def _linked_rules(self, db, locator):
        row = db.execute(f"""SELECT r.source_path, i.digest, r.digest AS rules_digest FROM skill_library l
            JOIN skill_installations i ON i.rowid=({_DEFAULT_INSTALLATION_ROW})
            JOIN skill_acceptance_rules r ON r.version=i.version
            WHERE l.source_kind='local' AND l.source_locator=? AND l.category='personal'""", (locator,)).fetchone()
        if row:
            try:
                shared = self.install_directory
                if shared and Path(locator).parent == shared.personal:
                    snapshot = shared.personal_rules(Path(locator).name, row['digest'], updating=True)
                    if snapshot and snapshot[2] != row['rules_digest']:
                        return None  # 当前共享版本优先，避免旧实例写回旧标准。
                if self.install_directory and Path(row['source_path']) == self.install_directory.rule_file(Path(locator).name):
                    if not Path(row['source_path']).is_file():
                        raise StateConflict('共享规则丢失')
                    return None
                if row['source_path'] == AUTO and self.install_directory and Path(locator).parent == self.install_directory.personal:
                    return None  # 从共享目录重新核对，另一个实例可能已补充专用规则。
                return DEFAULT_RULES if row['source_path'] == AUTO else self._read_acceptance_rules(row['source_path'])
            except StateConflict as error:
                raise StateConflict('原验收规则无法读取，请重新指定规则文件。技能未更新。') from error

    def install_local(self, directory, *, personal=False, alias=None, for_invocation=False, expected_entry_sha256=None,
                      rules_path=None):
        directory = Path(directory).expanduser().absolute()
        shared = self.install_directory
        grouped = shared and directory.parent == shared.personal
        if grouped:
            if not shared.personal_group():
                raise StateConflict('无效的个人 Skill 分组')
            personal = True
        if rules_path is not None and not personal:
            raise StateConflict('此入口仅维护个人 Skill 的版本验收规则')
        rules = self._read_acceptance_rules(rules_path) if rules_path is not None else None
        try:
            package = read_package(directory)
            if shared and not personal:
                # 安装器会重新生成来源记录；与目录重扫使用同一份有效载荷。
                package = SkillPackage(tuple(item for item in package.files if item.path != 'provenance.json'))
            metadata = package.document.metadata
        except SkillFormatError as error:
            raise StateConflict(str(error)) from error
        if personal and any(item.path == 'provenance.json' for item in package.files):
            raise StateConflict('带有安装来源记录的包不能直接登记为个人 Skill，请从外部版本明确沉淀为个人副本')
        if for_invocation and _invocation_flag(metadata.get('user-invocable')) is False:
            raise StateConflict('该 Skill 已关闭用户直接调用')
        if expected_entry_sha256 is not None:
            entry = next(item for item in package.files if item.path == 'SKILL.md')
            if entry.digest != expected_entry_sha256:
                raise StateConflict('Skill 入口已变化，请重新调用并确认导入。')
        source = {'kind': 'local', 'path': str(directory.resolve()), 'content_sha256': package.digest,
                  'license': metadata.get('license'), 'adapted': False}
        if shared and personal:
            with self.store.session() as db:
                old = db.execute(f"""SELECT l.category,i.source FROM skill_library l
                    LEFT JOIN skill_installations i ON i.rowid=({_DEFAULT_INSTALLATION_ROW})
                    WHERE l.source_kind='local' AND l.source_locator=?""", (source['path'],)).fetchone()
            if old and old['category'] != 'personal':
                raise StateConflict('外部 Skill 请明确创建个人分支')
            if grouped or old:
                # Preserve already registered local identities and their frozen project versions.
                if old and old['source']:
                    prior = json.loads(old['source'])
                    for key in ('imported_from', 'origin', 'upstream_skill_id', 'upstream_version', 'upstream_source'):
                        if key in prior:
                            source[key] = prior[key]
                if grouped and not old and alias is None and _SKILL_ALIAS.fullmatch(directory.name):
                    alias = directory.name
            else:
                name = alias if alias is not None else metadata.get('name', directory.name)
                if not isinstance(name, str) or not _SKILL_ALIAS.fullmatch(name):
                    raise StateConflict('请指定有效的个人 Skill 别名')
                target = str((shared.personal / name).resolve())
                with self.store.session() as db:
                    prior = db.execute(f"""SELECT i.digest FROM skill_library l JOIN skill_installations i
                        ON i.rowid=({_DEFAULT_INSTALLATION_ROW}) WHERE l.source_kind='local' AND l.source_locator=?
                        AND json_extract(i.source,'$.imported_from')=?""", (target, source['path'])).fetchone()

                def register(path):
                    managed = source | {'path': str(path.resolve()), 'imported_from': source['path']}
                    current = rules
                    if current is None:
                        linked = shared.previous_import(name, source['path'], rules_path=True)
                        if linked:
                            current = self._read_acceptance_rules(linked)
                        else:
                            with self.store.session() as db:
                                current = self._linked_rules(db, target)
                            if current is None:
                                current = shared.personal_rules(name, package.digest, updating=True)
                    return shared.register_personal(name, package.digest, current, lambda: self._register(
                        package, managed, managed['path'], name, category='personal', alias=name, rules=current),
                        source=source['path'])

                previous = prior['digest'] if prior else shared.previous_import(name, source['path'])
                return shared.publish_personal(name, package, register, previous=previous)
            if grouped:
                with shared.locked():
                    if read_package(directory).digest != package.digest:
                        raise StateConflict('技能已变化，请重新确认。')
                    if rules is None:
                        with self.store.session() as db:
                            rules = self._linked_rules(db, source['path'])
                        if rules is None:
                            rules = shared.personal_rules(directory.name, package.digest, updating=True)
                    return shared.register_personal(directory.name, package.digest, rules, lambda: self._register(
                        package, source, source['path'], directory.name, category='personal', alias=alias, rules=rules),
                        source=source.get('imported_from'))
        if not personal and self.install_directory is not None:
            requested_alias = alias or metadata.get('name') or directory.name
            if not isinstance(requested_alias, str) or not _SKILL_ALIAS.fullmatch(requested_alias):
                raise StateConflict('请指定有效的外部 Skill 别名')
            source = source | {'storage_namespace': 'external-local'}

            def register(package, managed):
                return self._register(package, managed, source['path'], requested_alias,
                                      category='external', alias=alias, rules=rules)

            with shared.locked():
                return shared.publish_local(source, package, alias=requested_alias, register=register)
        return self._register(package, source, source['path'], directory.name,
                              category='personal' if personal else 'external', alias=alias, rules=rules)

    def fork_personal(self, version, *, alias):
        """明确创建独立个人身份，不改上游版本或继承启用状态。"""
        with self.store.session() as db:
            origin = self._detail(db, version)
            if origin['category'] != 'external':
                raise StateConflict('此入口仅用于将外部 Skill 明确复制为个人分支')
            package = self._snapshot(db, version, origin['digest'])
        source = {'kind': 'personal-fork', 'upstream_skill_id': origin['skill_id'],
                  'upstream_version': version, 'upstream_source': origin['source'],
                  'license': origin['source'].get('license'), 'content_sha256': package.digest,
                  'adapted': False}
        if self.install_directory:
            if not isinstance(alias, str) or not _SKILL_ALIAS.fullmatch(alias):
                raise StateConflict('请指定有效的个人 Skill 别名')

            def register(path):
                managed = source | {'kind': 'local', 'origin': 'personal-fork', 'path': str(path.resolve())}
                rules = self.install_directory.personal_rules(alias, package.digest) or DEFAULT_RULES
                return self.install_directory.register_personal(alias, package.digest, rules, lambda: self._register(
                    package, managed, managed['path'], alias, category='personal', alias=alias, rules=rules))

            return self.install_directory.publish_personal(alias, package, register)
        return self._register(package, source, json.dumps([version, alias]), alias,
                              category='personal', alias=alias)

    def _legacy_snapshot(self, db, version, expected_digest):
        rows = db.execute('SELECT path,content,digest FROM skill_package_files WHERE version=? ORDER BY path',
                          (version,)).fetchall()
        for row in rows:
            if sha256(row['content']).hexdigest() != row['digest']:
                raise StateConflict('Skill 文件快照哈希不匹配')
            parts = row['path'].split('/')
            if any(part in ('', '.', '..') for part in parts) or '\\' in row['path'] or '\0' in row['path']:
                raise StateConflict('Skill 快照包含非法相对路径')
        package = SkillPackage(tuple(PackageFile(row['path'], row['content']) for row in rows))
        if package.digest != expected_digest:
            raise StateConflict('Skill 包清单不完整')
        return package

    def _migrate_installed_files(self, db):
        versions = db.execute("""SELECT DISTINCT i.version,i.digest FROM skill_installations i
            JOIN skill_package_files f ON f.version=i.version""").fetchall()
        for row in versions:
            self._prepare_runtime_resources(self._legacy_snapshot(db, row['version'], row['digest']))
        if versions:
            db.execute("UPDATE skill_versions SET markdown='' WHERE id IN (SELECT version FROM skill_installations)")
        db.execute('DROP TABLE skill_package_files')

    def _disk_package(self, digest):
        return read_installed_package(Path(self.store.path).resolve().parent, digest)

    def _snapshot(self, db, version, expected_digest):
        package = self._disk_package(expected_digest)
        rules = db.execute('SELECT content,digest FROM skill_acceptance_rules WHERE version=?', (version,)).fetchone()
        if not rules and db.execute("""SELECT 1 FROM skill_installations i JOIN skill_library l ON l.id=i.skill_id
                WHERE i.version=? AND l.category='personal'""", (version,)).fetchone():
            raise StateConflict('个人技能缺少验收规则，请重新同步。')
        if rules and sha256(rules['content']).hexdigest() != rules['digest']:
            raise StateConflict('验收规则快照哈希不匹配')
        return package

    def trial_document(self, version):
        """读取待验版本的冻结正文，不能据此授权执行或发布。"""
        with self.store.session() as db:
            item = self._detail(db, version)
            if item['status'] not in ('pending', 'verified'):
                raise StateConflict('Skill 版本已拒绝，不能执行')
            return self._trial_document(db, version, item)

    def _trial_document(self, db, version, item, *, include_resources=False):
        package = self._snapshot(db, version, item['digest'])
        rules = db.execute('SELECT content,digest FROM skill_acceptance_rules WHERE version=?', (version,)).fetchone()
        document = package.document
        result = {'id': version, 'category': item['category'], 'markdown': document.markdown, 'metadata': document.metadata,
                'dependencies': document.dependencies, 'scope': None, 'memory_ids': [],
                'digest': package.digest,
                'acceptance_rules': {'text': rules['content'].decode('utf-8'), 'digest': rules['digest']} if rules else None}
        if include_resources:
            result['resources'] = self._resource_manifest(package)
        return result

    def runtime_resources(self, version):
        """按内容哈希缓存运行时资源，跨重启保持路径且每次核对完整快照。"""
        with self.store.session() as db:
            item = self._detail(db, version)
            if item['status'] not in ('pending', 'verified'):
                raise StateConflict('Skill 版本已拒绝，不能执行')
            package = self._snapshot(db, version, item['digest'])
        return self._resource_manifest(package) | {'office_kind': self._office_kind(package)}

    def _resource_manifest(self, package):
        root = Path(self.store.path).resolve().parent / 'skill-resources' / package.digest
        return {'root': root, 'files': tuple(root / file.path for file in package.files)}

    def _prepare_runtime_resources(self, package):
        root = Path(self.store.path).resolve().parent / 'skill-resources'
        if root.is_symlink():
            raise StateConflict('Skill 资源根目录不可为符号链接')
        root.mkdir(exist_ok=True, mode=0o700)
        target = root / package.digest
        if not target.exists() and not target.is_symlink():
            with TemporaryDirectory(prefix='prepare-', dir=root) as temporary:
                staging = Path(temporary) / 'package'
                staging.mkdir()
                for file in package.files:
                    path = staging / file.path
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(file.content)
                    path.chmod(0o400)
                try:
                    os.rename(staging, target)
                except OSError:
                    if not target.exists():
                        raise
        self._disk_package(package.digest)
        return {'root': target, 'files': tuple(target / file.path for file in package.files)}

    def sync_named_paths(self):
        """服务启动时补齐已有安装的命名目录。"""
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            versions = {row['alias']: row['version'] for row in self._default_versions(db)}
            versions.update(db.execute('SELECT alias,version FROM skill_product_versions').fetchall())
            for row in db.execute('SELECT alias FROM skill_library ORDER BY alias'):
                self._sync_named_path(db, row['alias'], versions.get(row['alias']))

    def _sync_default_path(self, db, alias):
        version = next((row['version'] for row in self._default_versions(db) if row['alias'] == alias), None)
        self._sync_named_path(db, alias, version)

    def _sync_named_path(self, db, alias, version):
        root = Path(self.store.path).resolve().parent / 'skills'
        if root.is_symlink():
            raise StateConflict('已安装 Skill 命名目录不能是符号链接')
        root.mkdir(mode=0o700, exist_ok=True)
        named = root / alias
        current = os.readlink(named) if named.is_symlink() else None
        if ((current is None and named.exists()) or
                (current is not None and not re.fullmatch(r'\.\./skill-resources/[0-9a-f]{64}', current))):
            raise StateConflict(f'Skill 命名路径已被其他文件占用：{named}')
        if version is None:
            named.unlink(missing_ok=True)
            return
        digest = db.execute('SELECT digest FROM skill_installations WHERE version=?', (version,)).fetchone()['digest']
        target = f'../skill-resources/{digest}'
        self._snapshot(db, version, digest)
        if current != target:
            with TemporaryDirectory(prefix='.prepare-', dir=root) as temporary:
                link = Path(temporary) / alias
                link.symlink_to(target, target_is_directory=True)
                os.replace(link, named)

    def _with_named_path(self, item):
        if self.install_directory and item['category'] == 'personal' and item['source']['kind'] == 'local':
            path = Path(item['source']['path'])
            if path.parent == self.install_directory.personal:
                return item | {'skill_path': str(path / 'SKILL.md')}
        if self.install_directory and (relative := item['source'].get('install_path')):
            return item | {'skill_path': str(self.install_directory.root / relative / 'SKILL.md')}
        named = Path(self.store.path).resolve().parent / 'skills' / item['alias']
        try:
            if named.is_symlink() and os.readlink(named) == f'../skill-resources/{item["digest"]}' and (named / 'SKILL.md').is_file():
                return item | {'skill_path': str(named / 'SKILL.md')}
        except FileNotFoundError:
            # An uninstall can remove the display link while this read is in progress.
            pass
        return item

    @contextmanager
    def resource_snapshot(self, version):
        """受控试用的资源准备；不授予工具权限，不表示版本通过验收。"""
        with self.store.session() as db:
            item = self._detail(db, version)
            if item['status'] == 'rejected':
                raise StateConflict('已拒绝的 Skill 版本不可准备执行资源')
            package = self._snapshot(db, version, item['digest'])
        root = Path(self.store.path).resolve().parent / 'skill-resources'
        root.mkdir(exist_ok=True, mode=0o700)
        with TemporaryDirectory(prefix='snapshot-', dir=root) as temporary:
            directory = Path(temporary)
            for file in package.files:
                target = directory / file.path
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open('xb') as stream:
                    stream.write(file.content)
                target.chmod(0o400)
            yield directory

    def _register(self, package, source, locator, default_alias, *, category, alias, rules=None):
        document = package.document
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            identity = db.execute('SELECT * FROM skill_library WHERE source_kind=? AND source_locator=?',
                                  (source['kind'], locator)).fetchone()
            # 目录和导入开关不是来源证明。即使移除来源文件，也不能把已登记的
            # 外部快照直接变成可接受个人预授权的新身份。
            if category == 'personal' and not identity and not source.get('upstream_version'):
                upstream = db.execute("""SELECT 1 FROM skill_installations i
                    JOIN skill_library l ON l.id=i.skill_id
                    WHERE i.digest=? AND l.category='external' LIMIT 1""", (package.digest,)).fetchone()
                if upstream:
                    raise StateConflict('该内容属于已安装的外部 Skill，请从原版本明确沉淀为个人副本')
            if identity:
                if identity['removed_at'] is not None:
                    raise StateConflict('该来源已卸载；请显式恢复历史身份后再安装，不自动恢复')
                owner = db.execute('SELECT category FROM skill_identities WHERE id=?', (identity['id'],)).fetchone()
                if owner['category'] != category:
                    raise StateConflict('不能通过重新安装改变 Skill 类别；请明确创建独立个人分支')
                if alias is not None and alias != identity['alias']:
                    raise StateConflict('重新安装不能隐式修改已有 Skill 别名')
                skill_id = identity['id']
                requested_alias = identity['alias']
                if rules is None and category == 'personal' and source['kind'] == 'local':
                    rules = self._linked_rules(db, locator)
                if category == 'personal' and rules is None:
                    rules = DEFAULT_RULES
                existing = db.execute("""SELECT i.version,i.status,json_extract(i.source,'$.kind') AS kind
                    FROM skill_installations i LEFT JOIN skill_acceptance_rules r ON r.version=i.version
                    WHERE i.skill_id=? AND i.digest=? AND (? IS NULL OR (r.digest=? AND r.source_path=?)
                        OR (r.version IS NULL AND i.status='pending' AND json_extract(i.source,'$.kind')='local'))
                    ORDER BY (r.version IS NOT NULL) DESC, i.rowid DESC LIMIT 1""",
                    (skill_id, package.digest, rules and rules[2], rules and rules[2], rules and rules[0])).fetchone()
                if existing:
                    if rules is not None:
                        self._freeze_acceptance_rules(db, existing['version'], existing['status'], rules)
                    db.execute('INSERT OR IGNORE INTO skill_install_sources(version,source) VALUES (?,?)',
                               (existing['version'], json.dumps(source, ensure_ascii=False)))
                    if source['kind'] in {'local', 'github', 'filesystem'} and existing['kind'] == source['kind'] and existing['status'] != 'rejected':
                        db.execute('UPDATE skill_library SET local_default_version=? WHERE id=?',
                                   (existing['version'], skill_id))
                    if category != 'builtin':
                        self._sync_default_path(db, requested_alias)
                    return self._with_named_path(self._detail(db, existing['version'])) | {'already_installed': True}

            else:
                requested_alias = alias if alias is not None else (default_alias if source['kind'] in {'github', 'filesystem'}
                                                                  else document.metadata.get('name', default_alias))
                if not isinstance(requested_alias, str) or not _SKILL_ALIAS.fullmatch(requested_alias):
                    raise StateConflict('Skill 别名须为 1–100 个小写字母、数字、下划线或连字符')
                if db.execute('SELECT 1 FROM skill_library WHERE alias=?', (requested_alias,)).fetchone():
                    raise StateConflict('该别名已被其他来源使用，请指定不同别名')
                skill_id = uuid4().hex
                db.execute('INSERT INTO skill_library(id,alias,category,source_kind,source_locator) VALUES (?,?,?,?,?)',
                           (skill_id, requested_alias, category, source['kind'], locator))
            parent = db.execute("SELECT version FROM skill_installations WHERE skill_id=? AND json_extract(source,'$.kind')!='rsi_candidate' ORDER BY rowid DESC LIMIT 1",
                                (skill_id,)).fetchone()
            self._prepare_runtime_resources(package)
            version = 'installed-' + uuid4().hex
            db.execute('''INSERT INTO skill_versions(id,markdown,metadata,dependencies,parent)
                          VALUES (?,?,?,?,?)''',
                       (version, '', json.dumps(document.metadata, ensure_ascii=False),
                        json.dumps(document.dependencies, ensure_ascii=False), parent['version'] if parent else None))
            identities.register(db, skill_id, category, {'kind': source['kind'], 'locator': locator})
            identities.attach(db, version, skill_id)
            db.execute('''INSERT INTO skill_installations(version,skill_id,digest,source,status,listing_fallback,office_kind,office_contract_revision)
                          VALUES (?,?,?,?,?,?,?,2)''',
                       (version, skill_id, package.digest, json.dumps(source, ensure_ascii=False), 'pending',
                        _first_skill_line(document.markdown), self._office_kind(package) or ''))
            db.execute('INSERT INTO skill_install_sources(version,source) VALUES (?,?)',
                       (version, json.dumps(source, ensure_ascii=False)))
            if category == 'personal':
                self._freeze_acceptance_rules(db, version, 'pending', rules or DEFAULT_RULES)
            if source['kind'] in {'local', 'github', 'filesystem'}:
                db.execute('UPDATE skill_library SET local_default_version=? WHERE id=?', (version, skill_id))
            if category != 'builtin':
                self._sync_default_path(db, requested_alias)
            return self._with_named_path(self._detail(db, version)) | {'already_installed': False}

    def _detail(self, db, version, *, identity_only=False):
        row = db.execute('''SELECT i.*,l.alias,l.category,l.source_kind,l.removed_at
                            FROM skill_installations i JOIN skill_library l ON l.id=i.skill_id
                            WHERE i.version=?''', (version,)).fetchone()
        if row is None:
            raise KeyError(version)
        item = dict(row)
        item.pop('listing_fallback')
        item.pop('office_kind')
        item.pop('office_contract_revision')
        item['identity'] = identities.get(db, version)
        item['category'] = item['identity']['category']
        item['source'] = json.loads(item['source'])
        item['storage_namespace'] = (item['source'].get('storage_namespace')
                                     or repository_namespace(item['source'].get('repository'))
                                     or ('personal' if item['category'] == 'personal' else None))
        item['qualified_alias'] = qualified_alias(item['alias'], item['category'], item['source'])
        if identity_only:
            return item
        document = db.execute('SELECT metadata,dependencies FROM skill_versions WHERE id=?', (version,)).fetchone()
        item['metadata'] = json.loads(document['metadata'])
        item['declared_dependencies'] = json.loads(document['dependencies'])
        item['project_bindings'] = [dict(row) for row in db.execute(
            'SELECT project_digest,version FROM installed_skill_bindings WHERE skill_id=? ORDER BY project_digest',
            (item['skill_id'],))]
        review = db.execute('SELECT * FROM skill_installation_reviews WHERE version=?', (version,)).fetchone()
        item['review'] = dict(review) if review else None
        publication = db.execute('SELECT * FROM skill_package_releases WHERE version=?', (version,)).fetchone()
        item['publication'] = dict(publication) if publication else None
        rules = db.execute('SELECT source_path,digest,created_at FROM skill_acceptance_rules WHERE version=?', (version,)).fetchone()
        item['acceptance_rules'] = dict(rules) if rules else None
        if rules and rules['source_path'] == AUTO:
            item['acceptance_rules']['automatic'] = True
        item['acquisitions'] = [dict(row) | {'source': json.loads(row['source'])} for row in db.execute(
            'SELECT id,source,acquired_at FROM skill_install_sources WHERE version=? ORDER BY id', (version,))]
        try:
            package = self._disk_package(item['digest'])
        except StateConflict as error:
            item.update(files=[], files_error=str(error))
        else:
            item['files'] = [{'path': file.path, 'digest': file.digest, 'bytes': len(file.content)}
                             for file in package.files]
        return item

    def detail(self, version):
        with self.store.session() as db:
            return self._with_named_path(self._detail(db, version))

    def list(self, *, include_removed=False):
        self._current_shared()
        with self.store.session() as db:
            return [self._with_named_path(self._detail(db, row['version'])) for row in
                    db.execute('''SELECT i.version FROM skill_installations i JOIN skill_library l ON l.id=i.skill_id
                                  WHERE (? OR l.removed_at IS NULL) ORDER BY i.rowid''', (include_removed,))]

    def read_file(self, version, path):
        """按精确相对路径读取冻结快照，不访问原始目录或授予 Runtime 权限。"""
        with self.store.session() as db:
            row = db.execute('SELECT digest FROM skill_installations WHERE version=?', (version,)).fetchone()
            if row is None:
                raise KeyError(version)
            for file in self._disk_package(row['digest']).files:
                if file.path == path:
                    return file.content, file.digest
            raise KeyError((version, path))


def read_installed_package(state, digest):
    root = state / 'skill-resources'
    if root.is_symlink():
        raise StateConflict('Skill 资源根目录不可为符号链接')
    if not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise StateConflict('Skill 包摘要格式无效')
    try:
        package = read_package(root / digest)
    except SkillFormatError as error:
        raise StateConflict('Skill 包清单不可读取或已变化') from error
    if package.digest != digest:
        raise StateConflict('Skill 包哈希不匹配')
    return package
