"""Rate-limited public GitHub discovery and compact, independently retained weekly observations."""

import asyncio
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from http.client import HTTPException
import json
import logging
from pathlib import Path
import re
import sqlite3
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from ..capabilities.network import fetch_bytes


SHANGHAI = ZoneInfo('Asia/Shanghai')
DAY = 86400
PAGES = 50
MAX_REQUESTS = 60
WEEK = 7 * DAY


def github_page(day, index):
    # Interleave five non-overlapping age groups so partial sweeps include new projects too.
    dates = [day - timedelta(days=n) for n in (30, 180, 730, 1825)]
    groups = [f'>={dates[0]}']
    groups.extend(f'{older}..{newer - timedelta(days=1)}' for newer, older in zip(dates, dates[1:]))
    groups.append(f'<{dates[-1]}')
    params = urlencode({'q': 'is:public stars:>0 created:' + groups[index % 5],
                        'sort': 'stars', 'order': 'desc', 'per_page': 100, 'page': index // 5 + 1})
    limit = 2_000_000
    _, raw = fetch_bytes('https://api.github.com/search/repositories?' + params, limit, direct=True, github_search=True)
    if len(raw) > limit:
        raise ValueError('GitHub response too large')
    data = json.loads(raw)
    if (not isinstance(data, dict) or data.get('incomplete_results') is not False
            or not isinstance(data.get('items'), list) or not 1 <= len(data['items']) <= 100):
        raise ValueError('Incomplete GitHub response')
    rows = []
    for item in data['items']:
        if not isinstance(item, dict) or item.get('private') is not False:
            continue
        key, name, stars = (item.get(k) for k in ('id', 'full_name', 'stargazers_count'))
        if (type(key) is not int or not 0 < key < 2**63 or type(stars) is not int or not 0 <= stars < 2**63
                or not isinstance(name, str) or not re.fullmatch(r'[\w-]{1,39}/[\w.-]{1,100}', name, re.ASCII)
                or name.split('/')[1] in ('.', '..')):
            continue
        description = item.get('description')
        rows.append((key, name, stars, description.encode()[:240].decode(errors='ignore') if isinstance(description, str) else ''))
    if not rows:
        raise ValueError('Missing public counts')
    return rows


class GithubStars:
    def __init__(self, path):
        self.path = Path(path)
        self.auth_failed = False

    @contextmanager
    def session(self):
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.row_factory = sqlite3.Row
            db.executescript('''
                CREATE TABLE IF NOT EXISTS sweep(day INTEGER PRIMARY KEY, page INTEGER DEFAULT 0,
                    tries INTEGER DEFAULT 0, requests INTEGER DEFAULT 0, next_at INTEGER DEFAULT 0,
                    skipped INTEGER DEFAULT 0, error TEXT);
                CREATE TABLE IF NOT EXISTS deferred(page INTEGER PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS pool(id INTEGER PRIMARY KEY, name TEXT, description TEXT);
                CREATE TABLE IF NOT EXISTS counts(day INTEGER,id INTEGER,stars INTEGER,observed INTEGER,
                    PRIMARY KEY(day,id)) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS rankings(day INTEGER PRIMARY KEY, report TEXT);
            ''')
            yield db

    def status(self):
        if not self.path.exists():
            return {'size': 0, 'pool': 0, 'days': 0, 'weeks': 0, 'sweep': None, 'deferred': 0}
        with self.session() as db:
            latest = db.execute('SELECT * FROM sweep ORDER BY day DESC LIMIT 1').fetchone()
            days = [r[0] for r in db.execute('SELECT DISTINCT day FROM counts')]
            today = latest['day'] if latest else 0
            return {'size': self.path.stat().st_size,
                    'deferred': db.execute('SELECT COUNT(*) FROM deferred').fetchone()[0],
                    'pool': db.execute('SELECT COUNT(*) FROM counts WHERE day=?', (today,)).fetchone()[0],
                    'days': sum(day > today - 14 * DAY for day in days),
                    'weeks': sum(datetime.fromtimestamp(day, SHANGHAI).weekday() == 0 for day in days),
                    'sweep': dict(latest) if latest else None}

    @staticmethod
    def _boundary(db, monday):
        # Prefer Monday. Only use adjacent dates actually observed, never extrapolate.
        for day in (monday, monday - DAY, monday + DAY):
            if db.execute('SELECT 1 FROM counts WHERE day=? LIMIT 1', (day,)).fetchone():
                return day
        return None

    def has_snapshot(self, boundary):
        if not self.path.exists():
            return False
        with self.session() as db:
            return self._boundary(db, boundary) is not None

    def collecting(self, day):
        if self.auth_failed:
            return False
        with self.session() as db:
            run = db.execute('SELECT * FROM sweep WHERE day=?', (day,)).fetchone()
            if not run:
                return True
            return run['requests'] < MAX_REQUESTS and (
                run['page'] < PAGES or bool(db.execute('SELECT 1 FROM deferred LIMIT 1').fetchone()))

    def ranking(self, end, *, archive=False):
        if not self.path.exists():
            return None
        with self.session() as db:
            db.execute('BEGIN IMMEDIATE' if archive else 'BEGIN')
            return self._ranking(db, end, archive=archive)

    @classmethod
    def _ranking(cls, db, end, *, archive):
        row = db.execute('SELECT report FROM rankings WHERE day=?', (end,)).fetchone()
        if row:
            return json.loads(row[0])
        first, day = cls._boundary(db, end - WEEK), cls._boundary(db, end)
        if first is None or day is None:
            return None
        coverage = db.execute('''SELECT COUNT(*) FROM counts a JOIN counts b ON a.id=b.id
                                 WHERE a.day=? AND b.day=?''', (first, day)).fetchone()[0]
        if not coverage:
            return
        top = db.execute('''SELECT b.id,p.name,p.description,a.stars AS start,b.stars AS finish,
            a.observed AS first_at,b.observed AS last_at FROM counts b JOIN counts a ON a.id=b.id
            JOIN pool p ON p.id=b.id WHERE a.day=? AND b.day=?
            ORDER BY b.stars-a.stars DESC,b.id LIMIT 5''', (first, day)).fetchall()

        def total(boundary):
            return db.execute('SELECT COUNT(*) FROM counts WHERE day=?', (boundary,)).fetchone()[0]
        report = {'coverage': coverage, 'missing_start': total(day) - coverage,
                  'missing_end': total(first) - coverage, 'top': [dict(row) for row in top]}
        if not top:
            return None
        if archive:
            db.execute('INSERT INTO rankings VALUES(?,?)', (end, json.dumps(report, ensure_ascii=False)))
        return report

    @staticmethod
    def _rotate(db, day):
        # One copy of metadata per ID. Keep adjacent-day names for late reports.
        db.execute('DELETE FROM pool WHERE id NOT IN (SELECT id FROM counts WHERE day>=?)', (day - 2 * DAY,))
        for (old,) in db.execute('SELECT DISTINCT day FROM counts WHERE day<=?', (day - 14 * DAY,)).fetchall():
            if old <= day - 8 * WEEK or datetime.fromtimestamp(old, SHANGHAI).weekday() != 0:
                db.execute('DELETE FROM counts WHERE day=?', (old,))
        db.execute('DELETE FROM deferred')
        db.execute('DELETE FROM sweep WHERE day<=?', (day - 8 * WEEK,))

    def step(self, authorized, *, clock=time.time, fetch=github_page):
        now = int(clock())
        if self.auth_failed or not authorized(now):
            return 5
        local = datetime.fromtimestamp(now, SHANGHAI)
        day = int(local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        monday = local.weekday() == 0
        with self.session() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('INSERT OR IGNORE INTO sweep(day) VALUES(?)', (day,)).rowcount:
                self._rotate(db, day)
            run = db.execute('SELECT * FROM sweep WHERE day=?', (day,)).fetchone()
            recovering = run['page'] == PAGES
            index = (db.execute('SELECT MIN(page) FROM deferred').fetchone()[0]
                     if recovering else run['page'])
            if index is None or run['requests'] >= MAX_REQUESTS:
                return min(300, day + 86400 - now)
            if run['next_at'] > now:
                return min(run['next_at'] - now, day + 86400 - now)
            db.execute('UPDATE sweep SET requests=requests+1,next_at=? WHERE day=?', (now + 45, day))
        error, delay, rows = None, 7, []
        try:
            rows = fetch(local.date(), index)
        except HTTPError as exc:
            error = f'GitHub HTTP {exc.code}'
            if exc.code == 401:
                self.auth_failed = True
                error += ' · 认证失败，请检查 GITHUB_TOKEN 并重启'
            if exc.code in (403, 429):
                remaining = (exc.headers or {}).get('X-RateLimit-Remaining', '')
                if remaining == '0':
                    error += ' · GitHub 请求额度已耗尽'
                elif exc.code == 429:
                    error += ' · 请求受限'
                else:
                    error += ' · 访问被拒，未确认原因'
                    if re.fullmatch(r'[0-9]{1,9}', remaining):
                        error += f'（剩余额度 {remaining}）'
                retry = (exc.headers or {}).get('Retry-After', '')
                reset = (exc.headers or {}).get('X-RateLimit-Reset', '')
                delay = max(60, int(retry) if retry.isdecimal() and len(retry) < 12 else 0,
                            int(reset) - now + 1 if reset.isdecimal() and len(reset) < 12 else 0)
            exc.close()
        except (ValueError, OSError, HTTPException, RecursionError) as exc:
            error = type(exc).__name__
        observed = int(clock())
        if not authorized(observed) or not day <= observed < day + 86400:
            return 5
        with self.session() as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT requests FROM sweep WHERE day=?', (day,)).fetchone()
            if not current or current[0] != run['requests'] + 1:
                return 7
            if rows:
                db.executemany('INSERT OR REPLACE INTO pool VALUES(?,?,?)',
                               ((key, name, desc) for key, name, _, desc in rows))
                db.executemany('INSERT OR IGNORE INTO counts VALUES(?,?,?,?)',
                               ((day, key, stars, observed) for key, _, stars, _ in rows))
            # After one retry, move on. Spend remaining requests on failed pages only once.
            page, skipped, tries = run['page'], run['skipped'], 0
            if recovering:
                db.execute('DELETE FROM deferred WHERE page=?', (index,))
                if not error:
                    skipped -= 1
            elif error and not run['tries']:
                tries = 1
            else:
                page += 1
                if error:
                    skipped += 1
                    db.execute('INSERT OR IGNORE INTO deferred VALUES(?)', (index,))
            db.execute('UPDATE sweep SET page=?,tries=?,skipped=?,error=?,next_at=? WHERE day=?',
                       (page, tries, skipped, error, observed + delay, day))
            done = run['requests'] + 1 >= MAX_REQUESTS or (
                page == PAGES and not db.execute('SELECT 1 FROM deferred LIMIT 1').fetchone())
            if monday and done:
                self._ranking(db, day, archive=True)

        return min(delay, day + 86400 - observed)

    async def collect(self, authorized):
        while True:
            try:
                delay = await asyncio.to_thread(self.step, authorized)
            except (sqlite3.Error, OSError, ValueError):
                logging.getLogger(__name__).warning('GitHub 采集暂时不可用，稍后重试')
                delay = 60
            await asyncio.sleep(delay)
