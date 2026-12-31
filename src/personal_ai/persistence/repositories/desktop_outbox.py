"""本机桌面通知发件箱。只保存来源定位，不复制消息、文件或权限。"""

import json
import logging
import time


logger = logging.getLogger(__name__)


class DesktopOutbox:
    # 已进入发送阶段的租约过期只能记为未知，不能根据进程退出推定尚未展示。
    LEASE = 150
    BACKOFF = (15, 60, 300)
    TERMINAL = frozenset({'unknown', 'shown', 'suppressed', 'failed', 'unavailable'})

    @staticmethod
    def install(db):
        # 首次升级时，旧发送记录没有可验证的回执。只收口在途状态，不补建历史通知。
        if not db.in_transaction:
            db.execute('BEGIN IMMEDIATE')
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'desktop_outbox' not in tables:
            if 'calendar_runs' in tables and 'notice' in {r[1] for r in db.execute('PRAGMA table_info(calendar_runs)')}:
                db.execute("UPDATE calendar_runs SET notice='unknown' WHERE notice='queued'")
            if 'runtime_delivery_attempts' in tables:
                db.execute("""UPDATE runtime_delivery_attempts SET status='unknown',retry_allowed=0,
                    finished_at=strftime('%Y-%m-%dT%H:%M:%f+00:00','now')
                    WHERE channel='desktop' AND status='sending'""")
        db.execute('''CREATE TABLE IF NOT EXISTS desktop_outbox (
            id INTEGER PRIMARY KEY, source TEXT NOT NULL, reference TEXT NOT NULL,
            state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            next_at REAL, expires REAL NOT NULL, UNIQUE(source,reference))''')
        db.execute('''CREATE INDEX IF NOT EXISTS desktop_outbox_due
                      ON desktop_outbox(source,next_at) WHERE next_at IS NOT NULL''')

    @staticmethod
    def enqueue(db, source, reference, expires):
        return db.execute("""INSERT INTO desktop_outbox(source,reference,state,next_at,expires)
            VALUES(?,?,'pending',0,?) ON CONFLICT(source,reference) DO NOTHING""",
            (source, json.dumps(reference, sort_keys=True, separators=(',', ':')), expires)).rowcount

    def __init__(self, store, source, prepare, project=None):
        self.store, self.source = store, source
        self.prepare, self.project = prepare, project

    def _settle(self, db, item, state, now):
        retry = None
        if state in ('failed', 'unavailable') and item['attempts'] <= len(self.BACKOFF):
            due = now + self.BACKOFF[item['attempts'] - 1]
            if due < item['expires']:
                retry = due
        changed = db.execute("""UPDATE desktop_outbox SET state=?, next_at=?
            WHERE id=? AND state='sending' AND attempts=?""",
            (state, retry, item['id'], item['attempts'])).rowcount
        if changed and self.project:
            self.project(db, json.loads(item['reference']), state, item['attempts'])

    def _ack(self, item, result):
        with self.store.session() as db:
            self._settle(db, item, result if result in self.TERMINAL else 'unknown', time.time())

    def dispatch(self, notify, *, enabled=True, limit=16):
        # 空轮询不获取写锁。每次只在短事务中领取一条，不跨系统调用持锁。
        with self.store.session() as db:
            due = db.execute('''SELECT id FROM desktop_outbox WHERE source=? AND next_at<=?
                ORDER BY next_at,id LIMIT ?''', (self.source, time.time(), limit)).fetchall()
        for row in due:
            now = time.time()
            with self.store.session() as db:
                db.execute('BEGIN IMMEDIATE')
                item = db.execute('SELECT * FROM desktop_outbox WHERE id=? AND next_at<=?', (row[0], now)).fetchone()
                if not item:
                    continue
                if item['state'] == 'sending':
                    self._settle(db, item, 'unknown', now)
                    continue
                ref = json.loads(item['reference'])
                args = self.prepare(db, ref, now, item['attempts'] + 1) if enabled and now < item['expires'] else None
                item = db.execute("""UPDATE desktop_outbox SET state='sending', attempts=attempts+1,
                    next_at=? WHERE id=? RETURNING *""", (now + self.LEASE, row[0])).fetchone()
                if args is None or notify is None:
                    self._settle(db, item, 'suppressed' if args is None else 'unavailable', now)
                    continue
                if self.project:
                    self.project(db, ref, 'queued', item['attempts'])
            try:
                submitted = notify(*args, lambda result, entry=item: self._ack(entry, result))
            except Exception as error:
                logger.warning('桌面通知提交结果未知：%s', type(error).__name__)
                self._ack(item, 'unknown')
            else:
                if not submitted:
                    self._ack(item, 'unavailable')
