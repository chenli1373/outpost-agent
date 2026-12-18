"""Local daily diagnostics. Only the date and issue count outlive the scan."""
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


async def monitor(memory, busy, stop, heartbeat=None):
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
                await asyncio.to_thread(inspect, memory, automatic=True)
                if not busy():
                    from .learning import consolidate
                    await asyncio.to_thread(consolidate, memory)
                delay = 900
        except Exception:
            logging.getLogger(__name__).warning('本机记忆检查未完成，稍后重试。')
            delay = 900
