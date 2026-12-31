"""One local snapshot per active day, shared by daily, weekly and monthly retention."""
import asyncio
from datetime import date, datetime, timezone
import errno
from hashlib import file_digest, sha256
import json
import logging
import re
import shutil
import sqlite3
from uuid import uuid4

from .storage import backup_space
from .diagnostics import DATABASE, _INCOMPLETE, private_directory, regular, write_snapshot
from ..persistence.database import StateConflict, database_connection, database_problem


def configure(state, enabled):
    with database_connection(state / DATABASE) as db:
        db.execute("INSERT OR REPLACE INTO settings VALUES ('automatic_backup',?)", ('on' if enabled else 'off',))
    return {'enabled': enabled}


def _retained(names):
    keep = set()
    days = sorted(names, reverse=True)
    for key, limit in ((lambda d: d, 7), (lambda d: d.isocalendar()[:2], 4), (lambda d: (d.year, d.month), 6)):
        periods = set()
        for name in days:
            period = key(date.fromisoformat(name[:10]))
            if period not in periods:
                keep.add(name)
                periods.add(period)
                if len(periods) == limit:
                    break
    return keep


def _fingerprint(directory):
    if directory.is_symlink():
        raise StateConflict('备份目录已变化')
    private_directory(directory)
    files = []
    for path in sorted(directory.rglob('*')):
        if path.is_symlink():
            raise StateConflict('备份文件已变化')
        name = path.relative_to(directory).as_posix()
        if name == _INCOMPLETE:
            continue
        if path.is_dir():
            files.append((name, 'directory'))
        else:
            regular(path)
            with path.open('rb') as stream:
                files.append((name, file_digest(stream, 'sha256').hexdigest()))
    return sha256(json.dumps(files).encode()).hexdigest()


def _enabled(db):
    return db.execute("SELECT 1 FROM settings WHERE key='automatic_backup' AND value='on'").fetchone()


def _snapshot(db, state, today):
    version = db.execute('PRAGMA data_version').fetchone()[0]
    if not _enabled(db):
        return 'off'
    row = db.execute("SELECT value FROM settings WHERE key='automatic_snapshots'").fetchone()
    catalog = json.loads(row[0]) if row else {}
    if not isinstance(catalog, dict) or any(not re.fullmatch(r'\d{4}-\d\d-\d\d-[a-f0-9]{32}', k) for k in catalog):
        raise StateConflict('自动备份记录无法核对')
    root = state / 'automatic-backups'
    if root.is_symlink():
        raise StateConflict('自动备份目录已变化')
    root.mkdir(mode=0o700, exist_ok=True)
    private_directory(root)
    # Only an intact snapshot satisfies today's backup. Leave changed folders untouched.
    for name in list(catalog):
        if not name.startswith(today.isoformat()):
            continue
        folder = root / name
        try:
            if (not folder.is_symlink() and not (folder / _INCOMPLETE).exists()
                    and (folder / DATABASE).is_file() and _fingerprint(folder) == catalog[name]):
                return 'current'
        except (FileNotFoundError, StateConflict):
            pass
        del catalog[name]
    if shutil.disk_usage(state).free < backup_space((state / DATABASE).stat().st_size):
        raise OSError(errno.ENOSPC, 'Insufficient space')
    name = today.isoformat() + '-' + uuid4().hex
    folder = root / name
    folder.mkdir(mode=0o700)
    try:
        _, _, receipt = write_snapshot(state, folder, publish=False)
        catalog[name] = _fingerprint(folder)
        keep = _retained(catalog) | {name}
        db.execute('BEGIN IMMEDIATE')
        if db.execute('PRAGMA data_version').fetchone()[0] != version or not _enabled(db):
            db.rollback()
            shutil.rmtree(folder)
            return 'retry'
        (folder / _INCOMPLETE).unlink()
        db.execute("DELETE FROM settings WHERE key='last_backup_failure'")
        db.execute("INSERT OR REPLACE INTO settings VALUES ('last_backup',?)", (json.dumps(receipt),))
        db.execute("INSERT OR REPLACE INTO settings VALUES ('automatic_snapshots',?)",
                   (json.dumps({key: catalog[key] for key in keep}),))
        db.commit()
    except Exception:
        db.rollback()
        shutil.rmtree(folder, ignore_errors=True)
        raise
    # Never prune a manual backup or a snapshot the user has changed.
    for old in catalog.keys() - keep:
        try:
            if (not root.is_symlink() and not (root / old / _INCOMPLETE).exists()
                    and _fingerprint(root / old) == catalog[old] and _enabled(db)):
                shutil.rmtree(root / old)
        except (OSError, StateConflict):
            continue
    return 'saved'


def run_due(state, today=None):
    private_directory(state)
    regular(state / DATABASE)
    with database_connection(state / DATABASE) as db:
        try:
            return _snapshot(db, state, today or date.today())
        except (OSError, sqlite3.Error, ValueError) as error:
            db.rollback()
            reason = 'unverified'
            if getattr(error, 'errno', None) in (errno.ENOSPC, errno.EDQUOT) or database_problem(error) == 'full':
                reason = 'full'
            elif isinstance(error, PermissionError):
                reason = 'permission'
            db.execute("INSERT OR REPLACE INTO settings VALUES ('last_backup_failure',?)",
                       (json.dumps({'created_at': datetime.now(timezone.utc).isoformat(), 'reason': reason}),))
            return 'failed'


async def monitor(state, busy, wake, stop, heartbeat=None, succeeded=None, failure=None):
    from ..application.background_tasks import supervised_thread

    delay = 60
    while not stop.is_set():
        if heartbeat is not None:
            heartbeat(delay)
        try:
            await asyncio.wait_for(wake.wait(), timeout=delay)
        except TimeoutError:
            pass
        wake.clear()
        if stop.is_set():
            break
        delay = 60
        try:
            if not busy():
                outcome = await supervised_thread(run_due, state)
                if failure is not None:
                    failure(outcome == 'failed')
                if outcome == 'saved' and succeeded is not None:
                    succeeded()
                delay = {'off': 3600, 'current': 900, 'saved': 900, 'failed': 900}.get(outcome, 60)
        except Exception:
            if failure is not None:
                failure(True)
            logging.getLogger(__name__).warning('本次自动备份未完成，稍后重试。')
            delay = 900
