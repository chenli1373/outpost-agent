"""本机记忆检查与派生引用清理。维护回执只记录日期、计数和处理位置。"""
import asyncio
from datetime import date
import json
import logging


_KEY = 'personal_memory_check'


def receipt(memory):
    with memory.store.session() as db:
        row = db.execute('SELECT value FROM settings WHERE key=?', (_KEY,)).fetchone()
    if row:
        try:
            record = json.loads(row[0])
            if (isinstance(record, dict) and type(record.get('issues')) is int and record['issues'] >= 0
                    and date.fromisoformat(record['day']).isoformat() == record['day']):
                return {'day': record['day'], 'issues': record['issues']}
        except (ValueError, KeyError, TypeError):
            pass
    return None


def inspect(memory, *, automatic=False):
    day = date.today().isoformat()
    if automatic and (receipt(memory) or {}).get('day') == day:
        return None
    report = memory.personal_check()
    issues = sum(item['kind'] != '限时生效，暂时代替原偏好' for item in report['items'])
    with memory.store.session() as db:
        db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)',
                   (_KEY, json.dumps(dict(day=day, issues=issues))))
    return report


def _checkpoint(raw, day, epoch):
    try:
        saved = json.loads(raw)
        after = saved['after']
        cursor = saved['index_after']
        if (saved['day'] == day and saved['epoch'] == epoch
                and (cursor is None or type(cursor) is int and 0 <= cursor < 2**63)
                and type(saved['checked']) is int and saved['checked'] >= 0
                and (after is None or isinstance(after, list) and len(after) == 2
                     and all(type(n) is int and 0 <= n < 2**63 for n in after))):
            return saved
    except (ValueError, KeyError, TypeError):
        pass
    return dict(day=day, epoch=epoch, after=[0, 0], checked=0, index_after=0)


def maintain(memory, limit=16, *, busy=None):
    """分事务推进清理，来源失效立即重置扫描位置；读取过滤不依赖清理进度。"""
    from ..application.conversation_hardening import ConversationLedger
    from ..persistence.repositories.work_context import rebuild_index_page
    from ..persistence.repositories.work_dreams import maintain_next

    day = date.today().isoformat()
    for count in range(limit):
        if busy and busy():
            return count
        with memory.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='main_dream_queue'").fetchone():
                return count
            settings = dict(db.execute("""SELECT key,value FROM settings
                WHERE key IN ('chat_source_epoch','memory_sweep','chat_receipt_cursor')"""))
            epoch = settings.get('chat_source_epoch')
            saved = _checkpoint(settings.get('memory_sweep', '{}'), day, epoch)
            cursor = settings.get('chat_receipt_cursor')
            if cursor != '0':
                cursor = str(ConversationLedger.compact_page(db, cursor))
                db.execute("INSERT OR REPLACE INTO settings VALUES ('chat_receipt_cursor',?)", (cursor,))
            elif not saved['after'] and saved['index_after'] is None:
                return count
            if saved['index_after'] is not None:
                saved['index_after'] = rebuild_index_page(db, saved['index_after'])
            if saved['after']:
                saved['after'] = maintain_next(db, saved['after'])
                saved['checked'] += int(bool(saved['after']))
            db.execute("INSERT OR REPLACE INTO settings VALUES ('memory_sweep',?)", (json.dumps(saved),))
            if cursor == '0' and not saved['after'] and saved['index_after'] is None:
                return count
    return limit


async def monitor(memory, busy, stop, heartbeat=None, succeeded=None, failure=None):
    from ..application.background_tasks import supervised_thread

    delay = 60
    while not stop.is_set():
        if heartbeat is not None:
            heartbeat(delay)
        try:
            await asyncio.wait_for(stop.wait(), timeout=delay)
            break
        except TimeoutError:
            pass
        try:
            delay = 60
            if not busy():
                await supervised_thread(inspect, memory, automatic=True)
                if not busy():
                    from .learning import consolidate
                    await supervised_thread(consolidate, memory)
                if not busy():
                    checked = await supervised_thread(maintain, memory, busy=busy)
                    if failure is not None:
                        failure(False)
                    if checked and succeeded is not None:
                        succeeded()
                    delay = 60 if checked else 900
        except Exception:
            if failure is not None:
                failure(True)
            logging.getLogger(__name__).warning('本机记忆检查未完成，稍后重试。')
            delay = 900
