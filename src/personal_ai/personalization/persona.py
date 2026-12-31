"""Persistent, user-controlled presentation preferences for Personal AI."""

from dataclasses import dataclass
import json
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Iterable, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..domain.preference import address_preference
from ..persistence.database import StateConflict, Store


class PersonaProfile(BaseModel):
    model_config = ConfigDict(extra='forbid')

    name: str = Field(default='Personal AI', min_length=1, max_length=80)
    identity: str = Field(default='帮助用户完成研究、写作和工程任务的个人 Agent', max_length=500)
    traits: list[str] = Field(default_factory=lambda: ['直接', '理性', '细致'], max_length=8)
    tone: str = Field(default='平实、自然、克制', max_length=500)
    verbosity: Literal['low', 'medium', 'high'] = 'medium'
    initiative: Literal['low', 'medium', 'high'] = 'medium'
    directness: Literal['low', 'medium', 'high'] = 'high'
    humor: Literal['off', 'low', 'medium'] = 'off'
    language: Literal['zh-CN'] = 'zh-CN'
    address_user: str = Field(default='', max_length=80)
    forbidden_styles: list[str] = Field(
        default_factory=lambda: ['过度卖萌', '防御性措辞', '空泛鼓励'], max_length=12)
    examples: list[str] = Field(default_factory=list, max_length=4)


class PersonaChange(BaseModel):
    model_config = ConfigDict(extra='forbid')

    profile: PersonaProfile
    reason: str = Field(min_length=1, max_length=2000)
    base_version: int | None = Field(default=None, gt=0)


PersonaScope = tuple[Literal['project', 'task'], str]


@dataclass(frozen=True)
class ChatPersona:
    profile: PersonaProfile
    address_since: int

    def resolve_address(self, rows, priority):
        # 只缩小候选集，胜出的记忆仍须经过召回、预算和撤权检查。
        names = {r['id']: priority(r['id']) for r in rows if address_preference(r)}
        if not names:
            return self.profile, rows
        winner = max(names, key=lambda mid: (names[mid], mid))
        profile = self.profile
        if profile.address_user and names[winner] <= (False, self.address_since):
            winner = None
        else:
            profile = profile.model_copy(update={'address_user': ''})
        return profile, [r for r in rows if r['id'] not in names or r['id'] == winner]


class PersonaStore:
    def __init__(self, store: Store, path: Path | None = None):
        self.store = store
        self.path = path if path is not None else store.path.parent / 'persona.json'
        with store.session() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS persona_versions (
                    id INTEGER PRIMARY KEY,
                    profile TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS persona_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS persona_bindings (
                    scope_type TEXT NOT NULL,
                    scope_key TEXT NOT NULL,
                    version INTEGER NOT NULL REFERENCES persona_versions(id),
                    PRIMARY KEY(scope_type, scope_key)
                );
            ''')
            if db.execute('SELECT 1 FROM persona_versions LIMIT 1').fetchone() is None:
                version = db.execute(
                    'INSERT INTO persona_versions(profile,reason) VALUES (?,?)',
                    (PersonaProfile().model_dump_json(), '系统初始人格')).lastrowid
                db.execute('INSERT OR REPLACE INTO persona_settings VALUES (?,?)',
                           ('active_version', str(version)))

    def _row(self, db, version):
        row = db.execute('SELECT * FROM persona_versions WHERE id=?', (version,)).fetchone()
        if row is None:
            raise KeyError(version)
        return dict(row) | {'profile': PersonaProfile.model_validate_json(row['profile'])}

    def _read_file(self):
        try:
            return PersonaChange.model_validate_json(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as error:
            raise StateConflict(f'无法读取人格配置 {self.path}，请检查 JSON 格式、字段和文件权限。') from error

    def _write_file(self, profile, reason, *, create=False):
        change = PersonaChange(profile=profile, reason=reason)
        temporary = None
        try:
            with NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(change.model_dump_json(indent=2) + '\n')
            if create:
                self.path.hardlink_to(temporary)
            else:
                temporary.replace(self.path)
        except FileExistsError:
            if not create:
                raise
        except OSError as error:
            raise StateConflict(f'无法保存人格配置 {self.path}，请检查文件权限。') from error
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _record(self, db, change):
        version = db.execute('INSERT INTO persona_versions(profile,reason) VALUES (?,?)',
                             (change.profile.model_dump_json(), change.reason)).lastrowid
        self._mark_current(db, version)
        return self._row(db, version) | {'active': True}

    def _mark_current(self, db, version):
        previous = self._row(db, self._active_version(db))['profile']
        if previous.address_user != self._row(db, version)['profile'].address_user:
            db.execute('INSERT OR REPLACE INTO persona_settings VALUES (?,?)',
                       ('address_since', str(int(time.time()))))
        db.execute('INSERT OR REPLACE INTO persona_settings VALUES (?,?)', ('active_version', str(version)))

    def _archive(self, db, change, previous):
        if change.profile == previous['profile'] and change.reason == previous['reason']:
            return previous | {'profile': change.profile, 'active': True}
        return self._record(db, change)

    def _current(self, db):
        previous = self._row(db, self._active_version(db))
        change = self._read_file()
        if change is None:
            self._write_file(previous['profile'], previous['reason'], create=True)
            change = self._read_file()
            if change is None:
                raise StateConflict(f'人格配置 {self.path} 已被移除，请重试。')
        return self._archive(db, change, previous)

    def current(self):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            return self._current(db)

    def chat_persona(self):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            current = self._current(db)
            since = db.execute("SELECT value FROM persona_settings WHERE key='address_since'").fetchone()
            if since is not None:
                return ChatPersona(current['profile'], int(since['value']))
            # 升级已有库时回溯同一称呼的连续版本，不以最近一次修改语气的时间为准。
            start = 0
            for row in db.execute("""SELECT profile,strftime('%s',created_at) AS stamp
                                     FROM persona_versions WHERE id<=? ORDER BY id DESC""", (current['id'],)):
                if json.loads(row['profile']).get('address_user', '') != current['profile'].address_user:
                    break
                start = int(row['stamp'])
            db.execute('INSERT INTO persona_settings VALUES (?,?)', ('address_since', str(start)))
            return ChatPersona(current['profile'], start)

    def versions(self):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                active_id = self._current(db)['id']
            except StateConflict:
                active_id = None  # History must remain available for recovery.
            return [dict(row) | {'active': row['id'] == active_id}
                    for row in db.execute(
                        'SELECT id,reason,created_at FROM persona_versions ORDER BY id DESC')]

    def save(self, change: PersonaChange):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            active = self._current(db)
            if change.base_version is not None and change.base_version != active['id']:
                raise StateConflict('当前人格已变化，请重新查看或生成提案')
            result = self._record(db, change)
            self._write_file(change.profile, change.reason)
            return result

    def rollback(self, version):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            restored = self._row(db, version)
            try:
                change = self._read_file()
            except StateConflict:
                change = None  # An explicit rollback can recover a malformed file.
            if change is not None:
                self._archive(db, change, self._row(db, self._active_version(db)))
            self._mark_current(db, version)
            self._write_file(restored['profile'], restored['reason'])
            return restored | {'active': True}

    def bind(self, scope_type: str, scope_key: str, version: int):
        if scope_type not in {'project', 'task'}:
            raise ValueError('Persona scope must be project or task')
        if not scope_key or not scope_key.strip():
            raise ValueError('Persona scope key is required')
        with self.store.session() as db:
            if db.execute('SELECT 1 FROM persona_versions WHERE id=?', (version,)).fetchone() is None:
                raise KeyError(version)
            db.execute('''INSERT INTO persona_bindings(scope_type,scope_key,version)
                          VALUES (?,?,?)
                          ON CONFLICT(scope_type,scope_key) DO UPDATE SET version=excluded.version''',
                       (scope_type, scope_key, version))
            return {'scope_type': scope_type, 'scope_key': scope_key, 'version': version}

    def unbind(self, scope_type: str, scope_key: str):
        if scope_type not in {'project', 'task'}:
            raise ValueError('Persona scope must be project or task')
        with self.store.session() as db:
            return db.execute('DELETE FROM persona_bindings WHERE scope_type=? AND scope_key=?',
                              (scope_type, scope_key)).rowcount > 0

    def bindings(self):
        with self.store.session() as db:
            return [dict(row) for row in db.execute(
                'SELECT scope_type,scope_key,version FROM persona_bindings ORDER BY scope_type,scope_key')]

    def resolve(self, scopes: Iterable[PersonaScope] = (), *, global_persona=None):
        """Resolve the most specific bound version, falling back to global."""
        if global_persona is None:
            global_persona = self.current()
        with self.store.session() as db:
            selected = global_persona | {'scope_type': 'global', 'scope_key': None}
            for scope_type, scope_key in scopes:
                if scope_type not in {'project', 'task'} or not scope_key:
                    continue
                row = db.execute('''SELECT version FROM persona_bindings
                                    WHERE scope_type=? AND scope_key=?''',
                                 (scope_type, scope_key)).fetchone()
                if row is not None:
                    selected = self._row(db, int(row['version'])) | {
                        'scope_type': scope_type, 'scope_key': scope_key,
                    }
            selected['active'] = selected['scope_type'] == 'global'
            return selected

    def prompt_for(self, scopes: Iterable[PersonaScope] = (), *, global_persona=None, worker=False):
        profile = self.resolve(scopes, global_persona=global_persona)['profile']
        return self.render_prompt(profile, worker=worker)

    def prompt(self):
        return self.prompt_for()

    @staticmethod
    def render_prompt(profile: PersonaProfile, *, worker=False):
        lines = [
            '以下是 Personal AI 的人格与表达偏好。它只影响表达方式，不得覆盖当前用户明确要求、任务 Skill、专业标准、权限或强制审查规则。',
            '详略：' + _DETAIL[profile.verbosity],
            '判断：' + _DIRECT[profile.directness],
            '禁用表达：' + '、'.join(profile.forbidden_styles),
        ]
        if worker:
            lines.extend((
                '给用户回话时的性格：' + '、'.join(profile.traits),
                '仅用于和用户交流的语气：' + profile.tone,
                '文件内容和代写正文不套用上述口吻。按用户要求、受众和体裁写，避免混入助手自称、对用户的称呼或聊天习惯。',
            ))
            return '\n'.join(lines)
        lines.extend((f'名称：{profile.name}', f'身份：{profile.identity}',
                      '核心性格：' + '、'.join(profile.traits), f'语气：{profile.tone}',
                      '主动表达：' + _INITIATIVE[profile.initiative], '幽默：' + _HUMOR[profile.humor]))
        if profile.address_user:
            lines.append(f'对用户的称呼：{profile.address_user}')
        lines.append('只在自然时称呼用户。本轮明确要求、当前会话仍有效的临时约定优先；否则只用有效称呼，不沿用历史回复、示例中的叫法。')
        if profile.examples:
            lines.append('只参考节奏和分寸，不照搬句子、经历或口头禅：' + '；'.join(profile.examples))
        return '\n'.join(lines)

    @staticmethod
    def _active_version(db):
        setting = db.execute('SELECT value FROM persona_settings WHERE key=?',
                             ('active_version',)).fetchone()
        if setting is None:
            raise StateConflict('Active persona is not configured')
        return int(setting['value'])

    @staticmethod
    def dump(profile):
        return json.loads(profile.model_dump_json())


_DETAIL = {'low': '直说重点，能一句说完就停。', 'medium': '简单的事简答，复杂的事说清关键依据。',
           'high': '展开必要的细节、例子和取舍，不重复结论。'}
_DIRECT = {'low': '委婉指出分歧，不隐瞒风险。', 'medium': '坦诚说明理由，给对方判断空间。',
           'high': '有判断就直说，指出具体分歧和影响，不迎合。'}
_INITIATIVE = {'low': '跟随话题，不主动延伸。', 'medium': '有用时才补充一个角度。',
               'high': '合适时主动接一个有意思的细节或给出首选，不增加打扰或擅自行动。'}
_HUMOR = {'off': '不用玩笑。', 'low': '仅在轻松时偶尔诙谐。', 'medium': '轻松时可用反差和俏皮话，严肃话题和失误不调侃。'}
