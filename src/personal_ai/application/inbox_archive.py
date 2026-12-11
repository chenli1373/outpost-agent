"""Register local Inbox files without executing instructions in their contents."""

from datetime import datetime
import os
from pathlib import Path
import stat
from time import time_ns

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

    def receive(self, path, *, source='电脑', now=None):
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
            name, suffix = path.stem, path.suffix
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
                db.execute('INSERT OR IGNORE INTO inbox_materials(name,source,received_at,path) VALUES (?,?,?,?)',
                           (path.name, source, now.isoformat(), str(target)))
                break
            else:
                raise FileExistsError('Inbox 同名文件过多')
        # Commit the record before removing the drop-zone name. A retry reuses the same inode.
        current = path.lstat()
        archived = target.lstat()
        if (current.st_dev, current.st_ino) == (archived.st_dev, archived.st_ino) == (before.st_dev, before.st_ino):
            path.unlink()

    def scan(self):
        for path in sorted(self.root.iterdir()):
            if path.name.startswith('.'):
                continue
            try:
                info = path.lstat()
                if stat.S_ISREG(info.st_mode) and time_ns() - info.st_mtime_ns >= 1_000_000_000:
                    self.receive(path)
            except (FileNotFoundError, ValueError):
                continue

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
            return [{'name': name, 'items': [self._with_tasks(db, runtime, item)
                                            for item in candidates if item['in_period']]}
                    for name, candidates in inbox_requests(text, items)]

    @staticmethod
    def _with_tasks(db, runtime, item):
        linked = db.execute('''SELECT DISTINCT e.task_id, t.status, t.session_name, t.goal
            FROM runtime_events e JOIN runtime_tasks t ON t.id=e.task_id
            JOIN json_each(e.detail,'$.inbox_paths') p
            WHERE e.type='user_message' AND t.session_deleted_at IS NULL AND p.value=?
            ORDER BY e.task_id DESC''', (item['path'],)).fetchall() if runtime is not None else []
        tasks = [dict(task) | {'files': list(dict.fromkeys(runtime.project_archives(task['task_id']).values()))}
                 for task in linked]
        return {key: value for key, value in dict(item).items() if key != 'in_period'} | {'tasks': tasks}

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
                result.append(self._with_tasks(db, runtime, row))
                if len(result) == limit:
                    break
            return result
