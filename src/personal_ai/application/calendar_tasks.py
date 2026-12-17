"""Persistent calendar occurrences and local report delivery."""

import asyncio
import json
import math
import re
import sqlite3
import time

from datetime import datetime, timezone
from hashlib import sha256
from html import escape
from pathlib import Path

from markdown_it import MarkdownIt

from .legacy_reports import ExistingReports, SHANGHAI, next_weekly, weekly_bounds
from .scheduled_reports import model_request, render_result, report_sources
from ..skills.scheduled.catalog import SOURCES
from ..skills.artifact_rules import checker
from ..skills.scheduled.contracts import Collection
from ..runtime.docker_sandbox import SandboxError
from ..artifacts.exports import _write_atomic
from ..capabilities.network import web_fetch_options, weekly_search_proxy
from ..runtime.web_evidence import web_sources
from ..skills.scheduled.articles import verify_articles
from ..domain.calls import ToolResult
from ..persistence.database import StateConflict
from ..policy.permissions import PermissionBroker


def _checked_content(spec, content):
    if rules := spec.get('artifact_checks'):
        findings = checker(rules)(content)
        if findings:
            return '> 草稿待核对 · ' + '；'.join(findings) + '\n\n' + content, True
    return content, False


class ScheduledNetworkGateway:
    def __init__(self, gateway, runtime, task_id, session_id, authorized, *, weekly=False, report_search=None):
        self.report_search = report_search
        self.weekly = weekly
        self.gateway = gateway
        self.runtime = runtime
        self.task_id = task_id
        self.session_id = session_id
        self.authorized = authorized

    async def execute(self, call, binding):
        if binding.pi_name not in ('web_fetch', 'web_search') or not self.authorized():
            return ToolResult('denied', '此联网操作不在当前定时授权内。')
        if binding.pi_name == 'web_fetch':
            try:
                urls, limit = web_fetch_options(call.arguments)
            except ValueError as error:
                return ToolResult('failed', str(error))
            if len(urls) != 1:
                return ToolResult('failed', '定时任务每次读取一个网页，以便精确记录重试和用量。')
            if self.report_search is not None:
                cached = self.report_search.expand(urls[0], limit)
                if cached is not None:
                    self.runtime.event(self.task_id, self.session_id, 'scheduled_search_expanded', {'call_id': call.id})
                    return cached
        token = weekly_search_proxy.set(self.weekly and binding.pi_name == 'web_search')
        try:
            return await self._execute_with_retries(call, binding)
        finally:
            weekly_search_proxy.reset(token)

    async def _execute_with_retries(self, call, binding):
        result = await self.gateway.execute(call, binding)
        for retry in (1, 2):
            if result.status != 'failed' or not result.retryable:
                break
            await asyncio.sleep(0.25 * retry)
            if not self.authorized() or not self.runtime.reserve_tool_call(self.task_id):
                break
            self.runtime.event(self.task_id, self.session_id, 'scheduled_network_retry',
                               {'tool': binding.pi_name, 'call_id': call.id, 'retry': retry})
            result = await self.gateway.execute(call, binding)
        return result


class CalendarTasks(ExistingReports):
    def __init__(self, store, output_root, *, skills=None, catalog=None):
        self.skills = skills
        self.jobs = {}
        self.next_poll = {}
        self.store = store
        self.output_root = Path(output_root)
        self.catalog = dict(SOURCES if catalog is None else catalog)
        self.sources = report_sources(Path(store.path).parent, self.catalog)
        with store.session() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS calendar_plans (
                    id INTEGER PRIMARY KEY, spec TEXT NOT NULL, due REAL,
                    state TEXT NOT NULL DEFAULT 'active', creation_key TEXT UNIQUE NOT NULL, creation_digest TEXT
                );
                CREATE TABLE IF NOT EXISTS calendar_state (
                    plan_id INTEGER PRIMARY KEY REFERENCES calendar_plans(id), data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS calendar_runs (
                    plan_id INTEGER NOT NULL REFERENCES calendar_plans(id), due REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', task_id INTEGER UNIQUE,
                    started REAL, reason TEXT, delivery TEXT NOT NULL DEFAULT 'pending', files TEXT,
                    spec TEXT, queued_at REAL, request_key TEXT, notice TEXT NOT NULL DEFAULT 'not_requested',
                    PRIMARY KEY (plan_id, due)
                );
            ''')

            if 'creation_digest' not in {item['name'] for item in db.execute('PRAGMA table_info(calendar_plans)')}:
                db.execute('ALTER TABLE calendar_plans ADD COLUMN creation_digest TEXT')
            for column, kind in (('spec', 'TEXT'), ('queued_at', 'REAL'), ('request_key', 'TEXT'),
                                 ('notice', "TEXT NOT NULL DEFAULT 'not_requested'"), ('parent_due', 'REAL'),
                                 ('module', 'TEXT'), ('report_data', 'TEXT'), ('finished', 'REAL'),
                                 ('extra_calls', 'INTEGER NOT NULL DEFAULT 0')):
                if column not in {item['name'] for item in db.execute('PRAGMA table_info(calendar_runs)')}:
                    db.execute(f'ALTER TABLE calendar_runs ADD COLUMN {column} {kind}')
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS calendar_manual_requests ON calendar_runs(request_key)')
            db.execute("""UPDATE calendar_runs SET spec=(SELECT spec FROM calendar_plans WHERE id=calendar_runs.plan_id)
                          WHERE spec IS NULL""")
            db.execute("UPDATE calendar_runs SET notice='unknown' WHERE notice='queued'")

    @staticmethod
    def _plan(row):
        return {'id': row['id'], 'due': row['due'], 'state': row['state'], 'spec': json.loads(row['spec'])}

    def existing_request(self, creation_key, digest):
        with self.store.session() as db:
            row = db.execute('SELECT * FROM calendar_plans WHERE creation_key=?', (creation_key,)).fetchone()
        if row is None:
            return None
        if row['creation_digest'] != digest:
            raise StateConflict('创建请求已用于不同的计划')
        return self._plan(row)

    def create(self, spec, due, creation_key, *, digest=None):
        payload = json.dumps(spec, ensure_ascii=False, sort_keys=True)
        digest = digest or sha256(f'{due}\n{payload}'.encode()).hexdigest()
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            # Only depend on immutable, previously created plans. Cycles cannot be introduced.
            if parent := spec.get('after_plan'):
                if not db.execute("SELECT 1 FROM calendar_plans WHERE id=? AND state='active'", (parent,)).fetchone():
                    raise StateConflict('前置计划不存在或未启用')
            db.execute('INSERT OR IGNORE INTO calendar_plans(spec,due,creation_key,creation_digest) VALUES(?,?,?,?)',
                       (payload, due, creation_key, digest))
            row = db.execute('SELECT * FROM calendar_plans WHERE creation_key=?', (creation_key,)).fetchone()
            if row['creation_digest'] != digest:
                raise StateConflict('创建请求已用于不同的计划')
            return self._plan(row)

    def list(self):
        with self.store.session() as db:
            # One snapshot for the whole list, without loading reports or counting model calls.
            rows = db.execute("""SELECT p.*, r.due AS last_due, r.started, r.status, r.reason, r.delivery,
                    r.notice, r.queued_at, json_extract(r.spec,'$.daily_available') AS daily,
                    (SELECT MAX(m.due) FROM calendar_runs m WHERE m.plan_id=p.id AND m.status='missed') AS missed
                FROM calendar_plans p LEFT JOIN calendar_runs r ON r.plan_id=p.id AND r.due=(
                    SELECT MAX(h.due) FROM calendar_runs h WHERE h.plan_id=p.id)
                ORDER BY p.id DESC""")
            plans = []
            for row in rows:
                plan = self._plan(row)
                if row['last_due'] is not None:
                    plan['latest'] = {k: row[k] for k in ('started', 'status', 'reason', 'delivery', 'notice',
                                                          'queued_at', 'daily')} | {'due': row['last_due']}
                    plan['last_missed'] = row['missed']
                plans.append(plan)
            return plans

    def history(self, plan_id):
        with self.store.session() as db:
            return [{key: row[key] for key in row.keys() if key != 'report_data'}
                    | {'files': json.loads(row['files']) if row['files'] else None,
                       'modules': {key: value[0] for key, value in json.loads(row['report_data'] or '{}').items()}}
                    for row in db.execute('''SELECT r.plan_id,r.due,r.status,r.task_id,r.started,r.finished,r.reason,r.delivery,r.files,r.queued_at,r.notice,r.parent_due,r.module,r.report_data,
                        (SELECT COUNT(*) FROM runtime_model_calls c WHERE c.task_id=r.task_id) + r.extra_calls AS model_calls,
                        COALESCE((SELECT t.tool_calls FROM runtime_tasks t WHERE t.id=r.task_id),0) AS tool_calls
                    FROM calendar_runs r WHERE plan_id=? ORDER BY due DESC''', (plan_id,))]

    def control(self, plan_id, action):
        target = {'pause': 'paused', 'resume': 'active', 'cancel': 'cancelled'}[action]
        with self.store.session() as db:
            row = db.execute('UPDATE calendar_plans SET state=? WHERE id=? AND state!=\'cancelled\' RETURNING *',
                             (target, plan_id)).fetchone()
            if row is None:
                raise StateConflict('找不到可管理的定时任务')
            if target == 'active' and json.loads(row['spec'])['expires'] <= datetime.now(timezone.utc).timestamp():
                raise StateConflict('计划授权已过期，请重新确认并创建新计划')
            if target == 'cancelled':
                db.execute('DELETE FROM calendar_state WHERE plan_id=?', (plan_id,))
                db.execute("UPDATE calendar_runs SET status='cancelled', reason='plan_cancelled', delivery='not_delivered' "
                           "WHERE plan_id=? AND status='pending'", (plan_id,))
            return self._plan(row)

    def change(self, plan_id, now, *, due=None, text=None):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM calendar_plans WHERE id=?', (plan_id,)).fetchone()
            if row is None or row['state'] == 'cancelled':
                raise StateConflict('找不到可修改的定时任务')
            plan = self._plan(row)
            spec = plan['spec']
            if spec['kind'] == 'weekly':
                raise StateConflict('技术周报采用已确认的固定内容和时间')
            if due is not None and spec.get('daily_available'):
                raise StateConflict('每日首次在线计划没有固定时刻，请新建定时计划。')
            if due is not None and not now < due < spec['expires']:
                raise StateConflict('新时间必须晚于现在并在原授权期内')
            if text is not None:
                text = text.strip()
                if not text:
                    raise StateConflict('任务内容不能为空')
                if spec.get('skill') and text != spec['text']:
                    raise StateConflict('已固定 Skill 与输入范围，请新建计划并重新确认。')
                spec.update(text=text, title=text[:80])
            row = db.execute('UPDATE calendar_plans SET due=?, spec=? WHERE id=? RETURNING *',
                             (due if due is not None else plan['due'], json.dumps(spec, ensure_ascii=False, sort_keys=True),
                              plan_id)).fetchone()
            return self._plan(row)

    def run_now(self, plan_id, now, request_key, *, weekly_due=None):
        # Bring currently due normal occurrences into the queue before deduplicating.
        self._enqueue(now)
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM calendar_plans WHERE id=?', (plan_id,)).fetchone()
            if row is None or row['state'] != 'active':
                raise StateConflict('计划未启用')
            plan = self._plan(row)
            if now >= plan['spec']['expires']:
                raise StateConflict('原授权已经过期')
            existing = db.execute('SELECT plan_id,due,status FROM calendar_runs WHERE request_key=?', (request_key,)).fetchone()
            if existing is not None:
                if existing['plan_id'] != plan_id:
                    raise StateConflict('此请求已用于另一项计划')
                return dict(existing)
            if weekly_due is not None and plan['spec']['kind'] != 'weekly':
                raise StateConflict('只有技术周报可以指定周一期次')
            if plan['spec']['kind'] == 'weekly':
                due = weekly_due if weekly_due is not None else next_weekly(now) - 7 * 86400
                local = datetime.fromtimestamp(due, SHANGHAI)
                if due > now or (local.weekday(), local.hour, local.minute, local.second, local.microsecond) != (0, 9, 0, 0, 0):
                    raise StateConflict('请选择已开始的北京时间周一 09:00 期次')
                existing = db.execute('SELECT plan_id,due,status FROM calendar_runs WHERE plan_id=? AND due=?',
                                      (plan_id, due)).fetchone()
                if existing is not None and existing['status'] == 'missed':
                    db.execute("""UPDATE calendar_runs SET status='pending',delivery='pending',queued_at=?,request_key=?,
                                 reason='manual_makeup_after_miss' WHERE plan_id=? AND due=? AND queued_at IS NULL""",
                               (now, request_key, plan_id, due))
                elif existing is None:
                    db.execute('INSERT INTO calendar_runs(plan_id,due,spec,queued_at,request_key) VALUES(?,?,?,?,?)',
                               (plan_id, due, row['spec'], now, request_key))
            else:
                existing = db.execute("""SELECT plan_id,due,status FROM calendar_runs WHERE plan_id=?
                                      AND status IN ('pending','running') ORDER BY due LIMIT 1""", (plan_id,)).fetchone()
                if existing is not None:
                    return dict(existing)
                due = now
                db.execute('INSERT INTO calendar_runs(plan_id,due,spec,queued_at,request_key) VALUES(?,?,?,?,?)',
                           (plan_id, due, row['spec'], now, request_key))
            return dict(db.execute('SELECT plan_id,due,status FROM calendar_runs WHERE plan_id=? AND due=?',
                                   (plan_id, due)).fetchone())

    def _enqueue(self, now):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            plans = db.execute("SELECT * FROM calendar_plans WHERE state='active' AND due<=?", (now,)).fetchall()
            for raw in plans:
                plan = self._plan(raw)
                due, spec = plan['due'], plan['spec']
                repeat = spec['repeat_seconds']
                if due >= spec['expires']:
                    db.execute("UPDATE calendar_plans SET due=NULL, state='paused' WHERE id=?", (plan['id'],))
                    continue
                # Coalesce a long offline gap. An expired interval gets one explicit missed record.
                newest = due + int((now - due) // repeat) * repeat if repeat else due
                # Do not move a repeating plan past its last authorized occurrence on a late restart.
                if repeat and newest >= spec['expires'] and due < spec['expires']:
                    newest = due + ((math.nextafter(spec['expires'], -math.inf) - due) // repeat) * repeat
                if newest > due:
                    db.execute("INSERT OR IGNORE INTO calendar_runs(plan_id,due,status,reason,spec,delivery) VALUES(?,?,'missed',?,?,'not_delivered')",
                               (plan['id'], due, 'offline_occurrences_coalesced', raw['spec']))
                db.execute('INSERT OR IGNORE INTO calendar_runs(plan_id,due,spec) VALUES(?,?,?)',
                           (plan['id'], newest, raw['spec']))
                next_due = newest + repeat if repeat else None
                if now >= spec['expires']:
                    next_due = None
                db.execute('UPDATE calendar_plans SET due=? WHERE id=?', (next_due, plan['id']))
            return [dict(row) for row in db.execute('''SELECT r.*, p.state FROM calendar_runs r
                JOIN calendar_plans p ON p.id=r.plan_id
                WHERE r.status IN ('pending','running') ORDER BY r.due, r.plan_id''')]

    @staticmethod
    def _finish(db, row, status, reason=None, *, delivery='not_delivered', files=None, started=None,
                finished=None, report_data=None):
        return db.execute('''UPDATE calendar_runs SET status=?,reason=?,delivery=?,files=?,started=COALESCE(started,?),
            finished=?,report_data=?
            WHERE plan_id=? AND due=? AND status=?''',
            (status, reason, delivery, json.dumps(files) if files else None, started, finished,
             json.dumps(report_data, ensure_ascii=False) if report_data else None, row['plan_id'], row['due'], row['status'])).rowcount

    def _notify(self, row, notify, title):
        def record(status):
            with self.store.session() as db:
                db.execute('UPDATE calendar_runs SET notice=? WHERE plan_id=? AND due=?',
                           (status, row['plan_id'], row['due']))

        if notify is None:
            record('unavailable')
            return
        record('queued')
        if not notify(row['plan_id'], title, record):
            record('unavailable')

    def _source_grant(self, name, now, *, sampling=False):
        entry = self.catalog.get(name)
        if entry is None:
            return None
        with self.store.session() as db:
            return db.execute("""SELECT json_extract(spec,'$.sampling') FROM calendar_plans p WHERE state='active'
                AND json_extract(spec,'$.report_source')=? AND json_extract(spec,'$.expires')>?
                AND coalesce(json_extract(spec,'$.source_revision'),1)=?
                AND coalesce(json_extract(spec,'$.network'),0)=?
                AND (?=0 OR json_extract(spec,'$.sampling') IS NOT NULL)
                AND (due IS NOT NULL OR EXISTS (SELECT 1 FROM calendar_runs r WHERE r.plan_id=p.id
                    AND r.status IN ('pending','running'))) ORDER BY id DESC LIMIT 1""",
                              (name, now, entry.revision, entry.network, sampling)).fetchone()

    def source_authorized(self, name, now):
        return self._source_grant(name, now) is not None

    def source_binding(self, name, now):
        row = self._source_grant(name, now, sampling=True)
        return json.loads(row[0]) if row else None

    def _poll_sources(self, now):
        # A shared feed advances one bounded page per scheduled step. No permanent collector.
        for key, source in self.sources.items():
            if (key not in self.catalog or not self.catalog[key].collector or key in self.jobs
                    or now < self.next_poll.get(key, 0)):
                continue
            if self.source_authorized(key, now) or self._legacy_source_authorized(key, now):
                self._start_job(key, self._poll(key, source, now))

    async def _poll(self, key, source, now):
        try:
            def binding(at):
                return self.source_binding(key, at)

            # Even a cached page plan requires a current script grant.
            if grant := binding(now):
                await asyncio.to_thread(self.skills.check, grant)

            async def execute(grant, payload, authorize):
                def valid():
                    return grant is not None and binding(time.time()) == grant and authorize()

                if not valid():
                    raise StateConflict('采集授权已失效')
                return await self.skills.execute(grant, payload, valid)

            collection = Collection(lambda at: self.source_authorized(key, at),
                                    lambda at: self._legacy_source_authorized(key, at), binding, execute)
            delay = await source.poll(collection, now)
            if not isinstance(delay, (int, float)) or not math.isfinite(delay) or delay < 0:
                raise ValueError('无效采集间隔')
        except (StateConflict, SandboxError, sqlite3.Error, OSError, ValueError, KeyError, RecursionError):
            delay = 60
        self.next_poll[key] = now + delay

    def _ready(self, parent, due):
        day = datetime.fromtimestamp(due, SHANGHAI).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        with self.store.session() as db:
            return db.execute("""SELECT 1 FROM calendar_runs WHERE plan_id=? AND due>=? AND due<?
                AND status IN ('completed','reminded') LIMIT 1""", (parent, day, day + 86400)).fetchone() is not None

    def _start_job(self, key, coroutine):
        job = asyncio.create_task(coroutine)
        self.jobs[key] = job

        def done(task):
            self.jobs.pop(key, None)
            if not task.cancelled() and task.exception():
                asyncio.get_running_loop().call_exception_handler({'message': '定时执行失败', 'exception': task.exception()})

        job.add_done_callback(done)

    async def close(self):
        jobs = list(self.jobs.values())
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    async def _script(self, row, spec, now, notify, source=None, inputs=None):
        plan_id, due = row['plan_id'], row['due']
        end = min(spec['expires'], now + spec['time_limit'], (row['queued_at'] or due) + spec['window'])

        def authorized():
            with self.store.session() as db:
                return time.time() < end and db.execute("""SELECT 1 FROM calendar_plans p JOIN calendar_runs r
                    ON r.plan_id=p.id WHERE p.id=? AND p.state='active' AND r.due=? AND r.status='pending'""",
                    (plan_id, due)).fetchone() is not None

        try:
            if source:
                async with asyncio.timeout(max(0, end - time.time())):
                    result = await self.skills.execute(spec['transform'], inputs['payload'], authorized)
                spec['inputs'] = source.transform_result(spec, inputs, result)
                if not isinstance(spec['inputs'], dict) or 'payload' in spec['inputs']:
                    raise ValueError('数据转换未返回最终输入')
                json.dumps(spec['inputs'], allow_nan=False)
                if authorized():
                    with self.store.session() as db:
                        db.execute("UPDATE calendar_runs SET spec=? WHERE plan_id=? AND due=? AND status='pending'",
                                   (json.dumps(spec), plan_id, due))
                return
            with self.store.session() as db:
                state = db.execute('SELECT data FROM calendar_state WHERE plan_id=?', (plan_id,)).fetchone()
            payload = dict(text=spec['text'], due=due, state=json.loads(state[0]) if state else None)
            async with asyncio.timeout(max(0, end - time.time())):
                result = await self.skills.execute(spec['skill'], payload, authorized)
            body = result['markdown']
            if not isinstance(body, str) or not body.strip() or not authorized():
                raise ValueError('缺少有效结果或授权')
            target = self.output_root / 'scheduled' / str(plan_id) / f'{due:.6f}'
            with self.store.session() as db:
                db.execute('BEGIN IMMEDIATE')
                if not authorized():
                    return
                files = self._save_report(target, body, spec['title'])
                if 'state' in result:
                    db.execute('INSERT OR REPLACE INTO calendar_state VALUES(?,?)', (plan_id, json.dumps(result['state'])))
                self._finish(db, row, 'completed', started=now, finished=time.time(), delivery='local', files=files)
        except (TimeoutError, StateConflict, SandboxError, ValueError, TypeError, IndexError, OSError, KeyError, RecursionError, sqlite3.Error):
            with self.store.session() as db:
                self._finish(db, row, 'failed', 'script_failed', started=now, finished=time.time())
            return
        self._notify(row, notify, spec['title'] + '已保存')

    async def tick(self, runtime, now, *, free, validate_model, notify=None):
        if self.skills is not None:
            self._poll_sources(now)
        for row in self._enqueue(now):
            spec = json.loads(row['spec'])
            key = spec.get('report_source')
            source = self.sources.get(key)
            entry = self.catalog.get(key)
            if key and (not entry or source is None or spec.get('source_revision', 1) != entry.revision or
                        spec.get('network', False) != entry.network):
                if row['status'] == 'running' and runtime.has_live_job(row['task_id']):
                    await runtime.cancel(row['task_id'])
                with self.store.session() as db:
                    self._finish(db, row, 'failed', 'source_unavailable', finished=now)
                continue
            if row['status'] == 'running':
                task = runtime.runtime.task(row['task_id'])
                if task['status'] in {'running', 'paused'}:
                    expired = now >= min(spec['expires'], row['started'] + spec['time_limit'])
                    if runtime.has_live_job(row['task_id']):
                        if not expired and row['state'] == 'active':
                            continue
                        await runtime.cancel(row['task_id'])
                        with self.store.session() as db:
                            self._finish(db, row, 'cancelled', 'time_limit_or_plan_revoked', finished=now)
                        continue
                    session = runtime.runtime.latest_session(row['task_id'])
                    runtime.runtime.finish(row['task_id'], session['id'], 'interrupted', reason='service_stopped')
                    task = runtime.runtime.task(row['task_id'])
                ok = task['status'] == 'completed'
                reason = None if ok else task['status']
                status = 'completed' if ok else 'failed'
                files = results = None
                if spec['kind'] == 'weekly' or source or (spec.get('skill') and ok):
                    session = runtime.runtime.latest_session(row['task_id'])
                    reply = runtime.runtime.last_reply(session['id']) if ok else ''
                    try:
                        pages = self._read_sources(session['id'])
                        if spec.get('skill') and not source:
                            target = self.output_root / 'scheduled' / str(row['plan_id']) / f"{row['due']:.6f}"
                            reply, partial = _checked_content(spec, reply)
                            files = self._save_report(target, reply, spec['title'])
                        elif source:
                            files, partial, results = self._task_report(row, spec, reply, pages)
                        else:
                            files, partial, results = self._report(row, reply, pages)
                    except (ValueError, TypeError, KeyError, RecursionError):
                        status, reason = 'failed', 'source_failed'
                    except OSError:
                        status, reason = 'failed', 'report_save_failed'
                    else:
                        status = 'partial' if partial else 'completed'
                with self.store.session() as db:
                    saved = self._finish(db, row, status, reason,
                                         delivery='local' if files or (ok and not source and spec['kind'] != 'weekly') else 'not_delivered',
                                         files=files, report_data=results, finished=now)
                if saved and files:
                    self._notify(row, notify, spec['title'] + ('已保存' if status == 'completed' else '已部分生成'))
                continue
            if now >= spec['expires']:
                with self.store.session() as db:
                    self._finish(db, row, 'missed', 'authorization_expired', finished=now)
                    db.execute("UPDATE calendar_plans SET state='paused' WHERE id=? AND state='active'", (row['plan_id'],))
                continue
            if now >= (row['queued_at'] or row['due']) + spec['window']:
                with self.store.session() as db:
                    reason = 'window_elapsed_waiting_for_budget' if row['reason'] == 'waiting_for_budget' else 'window_elapsed'
                    self._finish(db, row, 'missed', reason, finished=now)
                continue
            if row['state'] != 'active':
                continue
            if (parent := spec.get('after_plan')) and not self._ready(parent, row['due']):
                if row['reason'] != 'waiting_for_parent':
                    with self.store.session() as db:
                        db.execute("UPDATE calendar_runs SET reason='waiting_for_parent' WHERE plan_id=? AND due=? AND status='pending'",
                                   (row['plan_id'], row['due']))
                continue
            binding = spec.get('skill')
            if (binding or spec.get('transform')) and self.skills is None:
                with self.store.session() as db:
                    self._finish(db, row, 'failed', 'skill_unavailable', finished=now)
                continue
            if binding and spec.get('declaration_version'):
                try:
                    await asyncio.to_thread(self.skills.check, binding)
                    if spec.get('sampling'):
                        await asyncio.to_thread(self.skills.check, spec['sampling'])
                except (StateConflict, ValueError, KeyError, OSError):
                    with self.store.session() as db:
                        self._finish(db, row, 'failed', 'skill_unavailable', finished=now)
                    continue
            if binding and binding['script']:
                if row['plan_id'] not in self.jobs:
                    self._start_job(row['plan_id'], self._script(row, spec, now, notify))
                continue
            if spec['kind'] == 'reminder':
                with self.store.session() as db:
                    saved = self._finish(db, row, 'reminded', 'delayed' if now - row['due'] >= 60 else None,
                                         delivery='local', started=now, finished=now)
                if saved:
                    self._notify(row, notify, '定时提醒（已延迟）' if now - row['due'] >= 60 else '定时提醒')
                continue
            if self._legacy_local_delivery(row, now, notify):
                continue
            if source:
                if row['plan_id'] in self.jobs:
                    continue
                try:
                    inputs = spec['inputs'] if 'inputs' in spec else source.prepare(spec, row['due'], now)
                    if inputs is not None:
                        if not isinstance(inputs, dict):
                            raise ValueError('数据源需要返回 JSON 对象')
                        json.dumps(inputs, allow_nan=False)
                except (OSError, ValueError, TypeError, KeyError, RecursionError, sqlite3.Error):
                    with self.store.session() as db:
                        self._finish(db, row, 'failed', 'source_failed', finished=now)
                    continue
                if inputs and 'payload' in inputs and spec.get('transform') and 'missing' not in inputs:
                    self._start_job(row['plan_id'], self._script(row, spec, now, notify, source, inputs))
                    continue
                if inputs is None:
                    if row['reason'] != 'waiting_for_source':
                        with self.store.session() as db:
                            db.execute("UPDATE calendar_runs SET reason='waiting_for_source' "
                                       "WHERE plan_id=? AND due=? AND status='pending'", (row['plan_id'], row['due']))
                    continue
                spec['inputs'] = inputs
                if 'missing' in inputs:
                    try:
                        files, _, results = self._task_report(row, spec, '', {})
                    except (ValueError, TypeError, KeyError, RecursionError):
                        with self.store.session() as db:
                            self._finish(db, row, 'failed', 'source_failed', started=now, finished=now)
                    except OSError:
                        with self.store.session() as db:
                            self._finish(db, row, 'failed', 'report_save_failed', started=now, finished=now)
                    else:
                        with self.store.session() as db:
                            saved = self._finish(db, row, 'partial', delivery='local', files=files,
                                                 started=now, finished=now, report_data=results)
                        if saved:
                            self._notify(row, notify, spec['title'] + '数据不足')
                    continue
            budget = self.store.automatic_usage()
            if budget['limit'] is None or budget['used'] >= budget['limit']:
                if row['reason'] != 'waiting_for_budget':
                    with self.store.session() as db:
                        db.execute("UPDATE calendar_runs SET reason='waiting_for_budget' "
                                   "WHERE plan_id=? AND due=? AND status='pending'", (row['plan_id'], row['due']))
                continue
            if not free:
                continue
            selection = spec['model']
            try:
                validate_model(selection)
            except (StateConflict, KeyError):
                with self.store.session() as db:
                    self._finish(db, row, 'failed', 'model_unavailable')
                continue
            try:
                if spec['kind'] == 'weekly':
                    prompt = self._legacy_prompt(spec, row)
                else:
                    prompt = await asyncio.to_thread(model_request, self.skills, spec, source, entry,
                                                     spec.get('inputs'))
            except (StateConflict, ValueError, OSError, KeyError):
                with self.store.session() as db:
                    self._finish(db, row, 'failed', 'skill_unavailable', finished=now)
                continue
            expiry = datetime.fromtimestamp(min(spec['expires'], now + spec['time_limit']), timezone.utc)
            permission = PermissionBroker()
            permission.authorize({'network.read'} if spec['network'] else set(), expires_at=expiry)

            def record(db, task_id, _session_id, _message_id):
                count = db.execute('''UPDATE calendar_runs SET status='running',task_id=?,started=?,spec=?,reason=NULL
                    WHERE plan_id=? AND due=? AND status='pending' AND EXISTS(
                        SELECT 1 FROM calendar_plans WHERE id=? AND state='active')''',
                    (task_id, now, json.dumps(spec), row['plan_id'], row['due'], row['plan_id'])).rowcount
                if not count:
                    raise StateConflict('本期已处理或计划已暂停')

            try:
                await runtime.submit(prompt, goal=spec['title'], mode='background', model_selection=selection,
                                     model_call_limit=spec['model_calls'], tool_call_limit=spec['tool_calls'],
                                     calendar_permission=permission, record_input=record,
                                     notify_completion=False)
            except StateConflict:
                continue
            free = False

    def _read_sources(self, session_id):
        # Only trust URLs paired with a successful, nonempty tool response. A batch
        # can contain failures even when the outer result succeeded.
        with self.store.session() as db:
            messages = db.execute("""SELECT m.content,c.tool FROM runtime_messages m JOIN runtime_tool_calls c
                ON c.session_id=m.session_id AND c.call_id=m.tool_call_id
                WHERE m.session_id=? AND m.role='tool' AND c.tool IN ('web_fetch','web_search') AND c.status='ok'""",
                (session_id,)).fetchall()
        sources = {}
        for message in messages:
            try:
                payload = json.loads(message['content'])
                summary = payload['summary']
                if not isinstance(summary, str):
                    continue
            except (ValueError, KeyError, TypeError, RecursionError):
                continue
            for url, body, _ in web_sources(message['tool'], summary, payload.get('data')):
                if body.strip():
                    sources.setdefault(url, []).append(' '.join(body.split()))
        return sources

    _ai_module = staticmethod(verify_articles)  # old combined report contract

    def _task_report(self, row, spec, reply, pages):
        entry = self.catalog[spec['report_source']]
        source = self.sources[entry.key]
        execution = entry.execution(spec)
        status, content = render_result(source, execution, spec, reply, pages, self._ai_module)
        stamp = datetime.fromtimestamp(row['due'], SHANGHAI).strftime('%Y-%m-%d %H:%M:%S')
        if status == 'completed':
            content, incomplete = _checked_content(spec, content)
            if incomplete:
                status = 'insufficient'
        title = execution.title or spec['title'].replace('\n', ' ')
        layout = execution.layout
        safe_title = re.sub(r'([\[\]<>`*_])', r'\\\1', title)
        body = f'# {safe_title}\n\n计划时间 {stamp}（北京时间） · {entry.label}\n\n{content}\n'
        target = self.output_root / 'scheduled' / str(row['plan_id']) / f"{row['due']:.6f}"
        files = self._save_report(target, body, title, layout=layout)
        return files, status not in ('completed', 'empty'), {'report': (status, content)}

    @staticmethod
    def _save_report(target, body, title, titles=(), *, layout=None):
        renderer = MarkdownIt('commonmark', {'html': False}).enable('table')
        tokens = renderer.parse(body)
        index = 0
        for pos, token in enumerate(tokens[:-1]):
            if index < len(titles) and token.type == 'heading_open' and tokens[pos + 1].content == titles[index]:
                index += 1
                token.attrSet('id', f'module-{index}')
        html = ('<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
                "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\">"
                '<meta name="viewport" content="width=device-width,initial-scale=1">'
                f'<title>{escape(title)}</title>')
        html += layout(renderer, tokens) if layout else (
                '<style>body{max-width:50rem;margin:auto;padding:2rem 5%;color:#233343;background:#fafbfc;'
                'font:1rem/1.8 system-ui;overflow-wrap:anywhere}h1{font-size:1.65rem;line-height:1.4}'
                'h2{margin-top:2.5rem;border-top:2px solid #187568;padding-top:1rem}a{color:#09665f}'
                'li{margin:.5rem 0}pre,table{overflow:auto;display:block}pre{background:#e9f0f3;padding:1rem}'
                'td,th{padding:.4rem .7rem;border:1px solid #bdcbd0}table{border-collapse:collapse}'
                '@media print{body{padding:0;background:white}h2,h3{break-after:avoid}pre{white-space:pre-wrap}}'
                '@media screen and (prefers-color-scheme:dark){body{background:#17212b;color:#e3ebf2}'
                'a{color:#74dbcb}pre{background:#233343}}</style>'
                + renderer.renderer.render(tokens, renderer.options, {}))
        _write_atomic(target / 'report.md', body)
        _write_atomic(target / 'report.html', html)
        return {'markdown': str(target / 'report.md'), 'html': str(target / 'report.html')}
