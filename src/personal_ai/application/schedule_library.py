"""Read-only projection of delivered calendar issues, with separate reading receipts."""
import json
from pathlib import Path
import re

from ..persistence.database import StateConflict


def documents(root, files):
    """Only expose existing files that resolve inside the configured output root."""
    result = {}
    for kind, path in files.items():
        try:
            base = root.resolve()
            target = Path(path).resolve(strict=True)
            if target.is_relative_to(base) and target.is_file():
                result[kind] = str(target.relative_to(base))
        except (OSError, RuntimeError, TypeError, ValueError):
            continue
    return result


def _safe_basename(path, root):
    if not isinstance(path, str):
        return ''
    target = Path(path)
    return target.name if target.is_relative_to(root) and '..' not in target.parts else ''


def issue_text(excerpt):
    # The scheduler stores a bounded, whitespace-normalized excerpt. Never read a report on list requests.
    text = (excerpt or '').strip()
    title = re.match(r'^《[^》]{1,90}》', text)
    if title:
        text = text[title.end():].lstrip()
    return (title.group() if title else ''), re.sub(r'^(?:#{1,6}\s+)', '', text).replace('**', '')


class ScheduleLibrary:
    def __init__(self, store, root):
        self.store = store
        self.root = root

    @staticmethod
    def install(db):
        db.executescript('''
            CREATE TABLE IF NOT EXISTS calendar_reads (
                plan_id INTEGER NOT NULL, due REAL NOT NULL, attempt INTEGER NOT NULL,
                PRIMARY KEY(plan_id,due),
                FOREIGN KEY(plan_id,due) REFERENCES calendar_runs(plan_id,due) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS calendar_issues ON calendar_runs(
                coalesce(finished,due),plan_id,due) WHERE files IS NOT NULL;
        ''')

    _from = ''' FROM calendar_runs r JOIN calendar_plans p ON p.id=r.plan_id
        LEFT JOIN calendar_reads a ON (a.plan_id,a.due,a.attempt)=(r.plan_id,r.due,r.attempt)
        WHERE p.hidden_at IS NULL AND r.files IS NOT NULL AND r.files!='{}' '''

    def mark(self, action, plan_id=None, due=None, attempt=None):
        identity = (plan_id, due, attempt)
        if action == 'all' and any(v is not None for v in identity):
            raise StateConflict('全部已读不能指定单期成果')
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            if action == 'all':
                db.execute('INSERT OR REPLACE INTO calendar_reads SELECT r.plan_id,r.due,r.attempt' +
                           self._from + ' AND a.plan_id IS NULL')
            else:
                args = identity
                if not db.execute('SELECT 1' + self._from +
                                  ' AND (r.plan_id,r.due,r.attempt)=(?,?,?)', args).fetchone():
                    raise StateConflict('这期成果已变更，请刷新后再试。')
                if action == 'read':
                    db.execute('INSERT OR REPLACE INTO calendar_reads VALUES (?,?,?)', args)
                elif action == 'unread':
                    db.execute('DELETE FROM calendar_reads WHERE plan_id=? AND due=? AND attempt=?', args)
                else:
                    raise StateConflict('阅读操作无效')
            return {'unread': db.execute('SELECT count(*)' + self._from + ' AND a.plan_id IS NULL').fetchone()[0]}

    def page(self, *, plan_id=None, cursor=None, start=None, end=None, unread=False, query='',
             direction=None, due=None, limit=24, summary=False):
        conditions, args = [], []
        for field, value in [('r.plan_id=?', plan_id), ('coalesce(r.finished,r.due)>=?', start),
                             ('coalesce(r.finished,r.due)<?', end)]:
            if value is not None:
                conditions.append(field)
                args.append(value)
        if unread:
            conditions.append('a.plan_id IS NULL')
        if query.strip():
            conditions.append('''(instr(lower(json_extract(p.spec,'$.title')),lower(?)) OR
              instr(lower(r.excerpt),lower(?)) OR EXISTS (SELECT 1 FROM json_each(r.files) f
              WHERE instr(lower(basename(f.value)),lower(?))))''')
            args.extend([query.strip(), query.strip(), query.strip()])
        if cursor:
            conditions.append('(coalesce(r.finished,r.due),r.plan_id,r.due)<(?,?,?)')
            args.extend(cursor)
        order = 'coalesce(r.finished,r.due) DESC,r.plan_id DESC,r.due DESC'
        if direction:
            if plan_id is None or due is None:
                raise StateConflict('请指定计划和期次')
            conditions.append({'older':'r.due<?','newer':'r.due>?','exact':'r.due=?'}[direction])
            args.append(due)
            order = 'r.due ASC' if direction == 'newer' else 'r.due DESC'
            limit = 1
        with self.store.session() as db:
            db.create_function('basename', 1, lambda path: _safe_basename(path, self.root))
            db.execute('BEGIN')
            counts = [dict(row) for row in db.execute('''SELECT r.plan_id,count(*) AS total,
                      count(*)-count(a.plan_id) AS unread,max(coalesce(r.finished,r.due)) AS latest'''+
                      self._from+' GROUP BY r.plan_id ORDER BY latest DESC')]
            result = {'plans':counts, 'unread':sum(row['unread'] for row in counts)}
            if summary:
                return result
            where = ''.join(' AND '+condition for condition in conditions)
            rows = db.execute('''SELECT r.plan_id,r.due,r.finished,r.status,r.attempt,r.started,r.stage,
                r.reason,r.files,r.excerpt,json_extract(p.spec,'$.title') AS plan_title,a.plan_id IS NULL AS unread,
                EXISTS(SELECT 1 FROM calendar_runs x WHERE x.plan_id=r.plan_id AND x.files IS NOT NULL
                       AND x.files!='{}' AND x.due<r.due) AS older,
                EXISTS(SELECT 1 FROM calendar_runs x WHERE x.plan_id=r.plan_id AND x.files IS NOT NULL
                       AND x.files!='{}' AND x.due>r.due) AS newer''' + self._from + where +
                ' ORDER BY ' + order + ' LIMIT ?', (*args, limit+1)).fetchall()
        issues = []
        for row in rows[:limit]:
            item = dict(row)
            files = json.loads(item.pop('files'))
            paths = documents(self.root, files)
            item['documents'] = [{'kind':kind, 'name':Path(path).name, 'path':path} for kind,path in paths.items()]
            item['missing'] = len(files)-len(paths)
            item['title'], item['excerpt'] = issue_text(item['excerpt'])
            issues.append(item)
        next_cursor = None
        if len(rows)>limit and not direction:
            last = issues[-1]
            next_cursor = [last['finished'] if last['finished'] is not None else last['due'], last['plan_id'], last['due']]
        return result | {'issues':issues, 'cursor':next_cursor}
