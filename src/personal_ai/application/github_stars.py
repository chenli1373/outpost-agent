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
WINDOW = 900
PAGES = 50
MAX_REQUESTS = 60
WEEK = 7 * 86400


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
                CREATE TABLE IF NOT EXISTS samples(day INTEGER,id INTEGER,stars INTEGER,observed INTEGER,
                    PRIMARY KEY(day,id)) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS rankings(day INTEGER PRIMARY KEY, report TEXT);
            ''')
            yield db

    def status(self):
        if not self.path.exists():
            return {'size': 0, 'pool': 0, 'weeks': 0, 'sample_days': 0, 'sweep': None, 'deferred': 0}
        with self.session() as db:
            latest = db.execute('SELECT * FROM sweep ORDER BY day DESC LIMIT 1').fetchone()
            return {'size': self.path.stat().st_size, 'deferred': db.execute('SELECT COUNT(*) FROM deferred').fetchone()[0], 'pool': db.execute('SELECT COUNT(*) FROM pool').fetchone()[0],
                    'sample_days': db.execute('SELECT COUNT(DISTINCT day) FROM samples').fetchone()[0],
                    'weeks': db.execute('SELECT COUNT(DISTINCT day) FROM counts').fetchone()[0],
                    'sweep': dict(latest) if latest else None}

    def has_snapshot(self, boundary):
        if not self.path.exists():
            return False
        with self.session() as db:
            return db.execute('SELECT 1 FROM counts WHERE day=? LIMIT 1', (boundary,)).fetchone() is not None

    def ranking(self, end):
        if not self.path.exists():
            return None
        with self.session() as db:
            row = db.execute('SELECT report FROM rankings WHERE day=?', (end,)).fetchone()
            return json.loads(row[0]) if row else None

    @staticmethod
    def _archive(db, day):
        if db.execute('SELECT 1 FROM rankings WHERE day=?', (day,)).fetchone():
            return
        first = day - WEEK
        report = GithubStars._compare(db, 'counts', first, day, 5)
        if not report:
            return
        db.execute('INSERT OR IGNORE INTO rankings VALUES(?,?)', (day, json.dumps(report, ensure_ascii=False)))

    @staticmethod
    def _compare(db, table, first, day, limit):
        # Only internal table names, never take a SQL identifier from a plan.
        if table not in ('samples', 'counts'):
            raise ValueError('未知计数表')
        coverage = db.execute(f'''SELECT COUNT(*) FROM {table} a JOIN {table} b ON a.id=b.id
                                 WHERE a.day=? AND b.day=?''', (first, day)).fetchone()[0]
        if not coverage:
            return
        top = db.execute(f'''SELECT b.id,p.name,p.description,a.stars AS start,b.stars AS finish,
            a.observed AS first_at,b.observed AS last_at FROM {table} b JOIN {table} a ON a.id=b.id
            JOIN pool p ON p.id=b.id WHERE a.day=? AND b.day=?
            ORDER BY b.stars-a.stars DESC,b.id LIMIT ?''', (first, day, limit)).fetchall()

        def total(boundary):
            return db.execute(f'SELECT COUNT(*) FROM {table} WHERE day=?', (boundary,)).fetchone()[0]
        if not top:
            return None
        return {'coverage': coverage, 'missing_start': total(day) - coverage,
                'missing_end': total(first) - coverage, 'top': [dict(row) for row in top]}

    def comparison(self, now, interval_days, limit, *, wait):
        """Return readiness and immutable inputs for one run, using observed dates only."""
        if not self.path.exists():
            return self.auth_failed or not wait, None
        local = datetime.fromtimestamp(now, SHANGHAI)
        day = int(local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        with self.session() as db:
            db.execute('BEGIN')
            run = db.execute('SELECT page,requests FROM sweep WHERE day=?', (day,)).fetchone()
            complete = run and (run['requests'] >= MAX_REQUESTS or (
                run['page'] == PAGES and not db.execute('SELECT 1 FROM deferred LIMIT 1').fetchone()))
            if wait and not self.auth_failed and not complete:
                return False, None
            target = day - interval_days * 86400
            for offset in ((0, -1, 1) if interval_days > 1 else (0,)):
                report = self._compare(db, 'samples', target + offset * 86400, day, limit)
                if report:
                    return True, report
            return True, None

    @classmethod
    def _finish_week(cls, db, day):
        cls._archive(db, day)
        db.execute('DELETE FROM counts WHERE day<?', (day - 7 * WEEK,))

    def step(self, authorized, *, clock=time.time, fetch=github_page, sample_authorized=None, legacy_authorized=None):
        now = int(clock())
        if self.auth_failed or not authorized(now):
            return 5
        local = datetime.fromtimestamp(now, SHANGHAI)
        day = int(local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        monday = local.weekday() == 0 and (legacy_authorized is None or legacy_authorized(now))
        with self.session() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('INSERT OR IGNORE INTO sweep(day) VALUES(?)', (day,)).rowcount:
                previous = day - (local.weekday() or 7) * 86400
                self._finish_week(db, previous)
                db.execute('DELETE FROM samples WHERE day<=?', (day - 14 * 86400,))
                db.execute('DELETE FROM pool')
                db.execute('DELETE FROM deferred')
            if monday and now >= day + WINDOW:
                self._finish_week(db, day)
            db.execute('DELETE FROM sweep WHERE day<?', (day - 56 * 86400,))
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
                if sample_authorized and sample_authorized(observed):
                    db.executemany('INSERT OR IGNORE INTO samples VALUES(?,?,?,?)',
                                   ((day, key, stars, observed) for key, _, stars, _ in rows))
                if monday and observed < day + WINDOW and (legacy_authorized is None or legacy_authorized(observed)):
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
            if monday and (done or now < day + WINDOW <= observed):
                self._finish_week(db, day)

        return min(delay, day + 86400 - observed)

    async def collect(self, authorized, sample_authorized=None, legacy_authorized=None):
        while True:
            try:
                delay = await asyncio.to_thread(self.step, authorized, sample_authorized=sample_authorized,
                                                legacy_authorized=legacy_authorized)
            except (sqlite3.Error, OSError, ValueError):
                logging.getLogger(__name__).warning('GitHub 采集暂时不可用，稍后重试')
                delay = 60
            await asyncio.sleep(delay)
