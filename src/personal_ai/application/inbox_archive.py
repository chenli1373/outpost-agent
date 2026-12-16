"""Register local Inbox files without executing instructions in their contents."""

from datetime import datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from time import time_ns
from tempfile import NamedTemporaryFile

from .inbox_mentions import inbox_names, inbox_requests


class InboxArchive:
    def __init__(self, root, store):
        self.root = Path(root).resolve()
        self.store = store
        with store.session() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS inbox_materials (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL, source TEXT NOT NULL,
                received_at TEXT NOT NULL, path TEXT NOT NULL UNIQUE, deferred INTEGER NOT NULL DEFAULT 0
            )''')
            if 'deferred' not in {row['name'] for row in db.execute('PRAGMA table_info(inbox_materials)')}:
                db.execute('ALTER TABLE inbox_materials ADD COLUMN deferred INTEGER NOT NULL DEFAULT 0')
            if 'wechat_source' not in {row['name'] for row in db.execute('PRAGMA table_info(inbox_materials)')}:
                db.execute('ALTER TABLE inbox_materials ADD COLUMN wechat_source TEXT')
            if 'wechat_identity' not in {row['name'] for row in db.execute('PRAGMA table_info(inbox_materials)')}:
                db.execute('ALTER TABLE inbox_materials ADD COLUMN wechat_identity TEXT')
            if 'legacy_ticket' not in {row['name'] for row in db.execute('PRAGMA table_info(inbox_materials)')}:
                db.execute('ALTER TABLE inbox_materials ADD COLUMN legacy_ticket INTEGER')
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS inbox_legacy_ticket ON inbox_materials(legacy_ticket)')
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS inbox_wechat_source ON inbox_materials(wechat_source)')

    def receive_wechat(self, name, data, source_id):
        if (not name or name.startswith('.') or '/' in name or '\\' in name
                or not name.isprintable() or len(name.encode('utf-8')) > 180):
            raise ValueError('微信附件文件名无效')
        with NamedTemporaryFile(dir=self.root, prefix='.wechat-', delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(data)
                stream.flush()
                return self.receive(temporary, source='微信', original_name=name, wechat_source=source_id,
                                    wechat_digest=sha256(data).hexdigest())
            finally:
                temporary.unlink(missing_ok=True)

    def receive(self, path, *, source='电脑', now=None, original_name=None, wechat_source=None, wechat_digest=None,
                legacy_ticket=None):
        path = Path(path)
        if source not in {'电脑', '微信'} or path.parent != self.root:
            raise ValueError('入箱来源或路径无效')
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            return
        now = now or datetime.now().astimezone()
        folder = self.root.joinpath(*now.strftime('%Y/%m/%d').split('/'))
        if folder.resolve() != folder:
            raise ValueError('Inbox 归档目录已重定向')
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            if legacy_ticket is not None and db.execute(
                    'SELECT 1 FROM inbox_materials WHERE legacy_ticket=?', (legacy_ticket,)).fetchone():
                return None
            previous = db.execute('SELECT path FROM inbox_materials WHERE wechat_source=?', (wechat_source,)).fetchone() if wechat_source else None
            if previous is not None:
                return Path(previous['path']).name
            display_name = original_name or path.name
            name, suffix = Path(display_name).stem, Path(display_name).suffix
            for index in range(10_000):
                label = '' if index == 0 else f'（{source}）'
                if index > 1:
                    label += f' ({index})'
                # Leave room for the suffix and collision marker on common filesystems.
                extension = suffix if index == 0 else os.fsdecode(os.fsencode(suffix)[:80])
                clipped = os.fsdecode(os.fsencode(name)[:255 - len(os.fsencode(label + extension))])
                target = folder / (clipped + label + extension)
                registered = db.execute('SELECT 1 FROM inbox_materials WHERE path=?', (str(target),)).fetchone()
                if registered and not target.exists():
                    continue
                try:
                    os.link(path, target, follow_symlinks=False)
                except FileExistsError:
                    current = target.lstat()
                    if (current.st_dev, current.st_ino) != (before.st_dev, before.st_ino):
                        continue
                current_target = target.lstat()
                if (current_target.st_dev, current_target.st_ino) != (before.st_dev, before.st_ino):
                    target.unlink()
                    return
                identity = f'{before.st_dev}:{before.st_ino}:{wechat_digest}' if wechat_source else None
                db.execute('''INSERT OR IGNORE INTO inbox_materials(name,source,received_at,path,wechat_source,wechat_identity,legacy_ticket)
                    VALUES (?,?,?,?,?,?,?)''', (display_name, source, now.isoformat(), str(target), wechat_source, identity, legacy_ticket))
                break
            else:
                raise FileExistsError('Inbox 同名文件过多')
        # Commit the record before removing the drop-zone name. A retry reuses the same inode.
        current = path.lstat()
        archived = target.lstat()
        if (current.st_dev, current.st_ino) == (archived.st_dev, archived.st_ino) == (before.st_dev, before.st_ino):
            path.unlink()
        return target.name

    def scan(self):
        self.expire_wechat()
        for path in sorted(self.root.iterdir()):
            if path.name.startswith('.'):
                continue
            try:
                info = path.lstat()
                if stat.S_ISREG(info.st_mode) and time_ns() - info.st_mtime_ns >= 1_000_000_000:
                    self.receive(path)
            except (FileNotFoundError, ValueError):
                continue

    def expire_wechat(self, *, now=None):
        cutoff = (now or datetime.now().astimezone()) - timedelta(days=7)
        with self.store.session() as db:
            # 入箱时 .wechat- 临时文件已清理。这里只撤销快捷回传，归档原件由用户管理。
            db.execute("""UPDATE inbox_materials SET wechat_identity=NULL WHERE wechat_identity IS NOT NULL
                AND julianday(received_at)<=julianday(?)""", (cutoff.isoformat(),))

    def wechat_copy(self, generation, name, *, max_bytes):
        self.expire_wechat()
        with self.store.session() as db:
            rows = db.execute('''SELECT path,wechat_identity FROM inbox_materials
                WHERE wechat_source LIKE ? AND wechat_identity IS NOT NULL''', (f'{generation}:%',)).fetchall()
        matches = [row for row in rows if Path(row['path']).name == name]
        if len(matches) != 1:
            raise ValueError('未找到当前绑定接收的对应附件')
        row = matches[0]
        path = Path(row['path'])
        if not path.is_relative_to(self.root) or path.resolve() != path:
            raise ValueError('Inbox 附件路径已变化')
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or not row['wechat_identity'].startswith(f'{info.st_dev}:{info.st_ino}:'):
                raise ValueError('Inbox 附件已变化')
            data = stream.read(max_bytes + 1)
        if not data or len(data) > max_bytes:
            raise ValueError('附件为空或超过发送上限')
        if sha256(data).hexdigest() != row['wechat_identity'].rsplit(':', 1)[1]:
            raise ValueError('Inbox 附件内容已变化')
        return data

    def for_chat(self, db, generation, *, ids=None, source=None, start=None, end=None):
        """只列本机入箱和本次绑定的材料，不向私聊暴露目录或其他会话内容。"""
        rows = db.execute('''SELECT id,path,name,received_at,source,deferred FROM inbox_materials
            WHERE (source='电脑' OR instr(wechat_source,?)=1)
            AND (? IS NULL OR source=?) AND (? IS NULL OR julianday(received_at)>=julianday(?))
            AND (? IS NULL OR julianday(received_at)<julianday(?))
            AND (? IS NULL OR id IN (SELECT value FROM json_each(?))) ORDER BY id DESC''',
            (generation + ':', source, source, start, start, end, end,
             None if ids is None else 1, json.dumps(ids)))
        for row in rows:
            path = Path(row['path'])
            if path.is_relative_to(self.root) and path.resolve() == path and path.is_file():
                yield dict(row)

    def document_copy(self, generation, number, name, *, max_bytes):
        with self.store.session() as db:
            item = next(self.for_chat(db, generation, ids=[number]), None)
        if not item or item['name'] != name:
            raise ValueError('收件箱材料已变化，请重新选择')
        path = Path(item['path'])
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= max_bytes:
                raise ValueError('文件为空或超过上传上限')
            data = stream.read(max_bytes + 1)
            if len(data) != info.st_size or not os.path.samestat(info, path.lstat()):
                raise ValueError('收件箱材料已变化')
        return data

    def contains(self, path):
        if not path.is_relative_to(self.root):
            return False
        with self.store.session() as db:
            return db.execute('SELECT 1 FROM inbox_materials WHERE path=?', (str(path),)).fetchone() is not None

    def defer(self, ids):
        with self.store.session() as db:
            db.executemany('UPDATE inbox_materials SET deferred=1 WHERE id=?', ((number,) for number in ids))

    def mentions(self, text, *, runtime=None, source=None, start=None, end=None):
        with self.store.session() as db:
            rows = db.execute("""SELECT *,
                (? IS NULL OR julianday(received_at)>=julianday(?)) AND
                (? IS NULL OR julianday(received_at)<julianday(?)) AS in_period
                FROM inbox_materials WHERE (instr(lower(?),lower(name))>0 OR instr(path,'（')>0)
                AND (? IS NULL OR source=?) ORDER BY id DESC""", (start, start, end, end, text, source, source))
            items = []
            for row in rows:
                item = dict(row)
                if not any(name.casefold() in text.casefold() for name in inbox_names(item)):
                    continue
                path = Path(item['path'])
                if path.resolve() == path and path.is_file():
                    items.append(item)
            uploads = self.upload_requests(db, items)
            return [{'name': name, 'items': [self._with_tasks(db, runtime, item, uploads)
                                            for item in candidates if item['in_period']]}
                    for name, candidates in inbox_requests(text, items)]

    @staticmethod
    def upload_requests(db, items, generation=None):
        """每批材料只查当前绑定的申请编号和状态，优先显示尚未结束的申请。"""
        if not items or not db.execute("SELECT 1 FROM pragma_table_info('wechat_document_questions') WHERE name='material_id'").fetchone():
            return {}
        rows = db.execute("""SELECT d.material_id,d.input_id,d.status,d.purpose FROM wechat_document_questions d
            JOIN wechat_private_inputs i ON i.id=d.input_id
            JOIN wechat_private_binding b ON b.generation=i.generation AND b.active=1
            WHERE d.material_id IN (SELECT value FROM json_each(?))
            AND (? IS NULL OR b.generation=?) AND i.status<>'revoked'
            ORDER BY d.status IN ('waiting','approved','running') DESC,d.input_id DESC""",
            (json.dumps([item['id'] for item in items]), generation, generation))
        latest = {}
        for row in rows:
            request = {'input_id': row['input_id'], 'status': row['status']}
            if row['purpose'] == 'office':
                request['purpose'] = 'office'
            latest.setdefault(row['material_id'], request)
        return {key: value for key, value in latest.items() if value['status'] not in ('revoked', 'completed')}

    @staticmethod
    def _with_tasks(db, runtime, item, uploads):
        linked = db.execute('''SELECT e.task_id, t.status, t.session_name, t.goal, max(e.created_at) AS handled_at
            FROM runtime_events e JOIN runtime_tasks t ON t.id=e.task_id
            JOIN json_each(e.detail,'$.inbox_paths') p
            WHERE e.type IN ('user_message','wechat_inbox_material') AND t.session_deleted_at IS NULL AND p.value=?
            GROUP BY e.task_id ORDER BY handled_at DESC, e.task_id DESC''', (item['path'],)).fetchall() if runtime is not None else []
        tasks = [dict(task) | {'files': list(dict.fromkeys(runtime.project_archives(task['task_id']).values()))}
                 for task in linked]
        request = uploads.get(item['id'])
        extra = {'upload_request': request} if request else {}
        return {key: value for key, value in dict(item).items()
                if key not in {'in_period', 'wechat_source', 'wechat_identity'}} | {'tasks': tasks} | extra

    def list(self, runtime, *, query='', source=None, start=None, end=None, before=None, limit=100):
        with self.store.session() as db:
            rows = db.execute('''SELECT * FROM inbox_materials
                WHERE (instr(lower(name),lower(?))>0 OR instr(lower(path),lower(?))>0)
                AND (? IS NULL OR source=?)
                AND (? IS NULL OR julianday(received_at)>=julianday(?))
                AND (? IS NULL OR julianday(received_at)<julianday(?))
                AND (? IS NULL OR id<?)
                ORDER BY id DESC''', (query, query, source, source, start, start, end, end, before, before))
            result = []
            for row in rows:
                path = Path(row['path'])
                if path.resolve() != path or not path.is_file():
                    continue
                result.append(row)
                if len(result) == limit:
                    break
            uploads = self.upload_requests(db, result)
            return [self._with_tasks(db, runtime, row, uploads) for row in result]
