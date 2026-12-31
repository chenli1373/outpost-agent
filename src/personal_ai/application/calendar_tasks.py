"""Persistent calendar occurrences and local report delivery."""

import asyncio
import json
import math
import re
import sqlite3
import time

from datetime import datetime, timezone, timedelta
from hashlib import sha256
from html import escape
from pathlib import Path

from markdown_it import MarkdownIt

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .background_tasks import supervised_thread
from .conversation_hardening import ExecutionAdmission
from ..persistence.repositories.desktop_outbox import DesktopOutbox
from .schedule_library import ScheduleLibrary, documents
from .scheduled_job import JobManifest, evaluate_answer, prepare_agent_prompt
DEFAULT_TIMEZONE = 'Asia/Shanghai'
SHANGHAI = ZoneInfo(DEFAULT_TIMEZONE)

# Only explicitly recoverable transient failures are retried automatically.
# Evidence gaps, permission errors and contract errors remain visible as-is.
MAX_RUN_RETRIES = 2
RETRY_BACKOFF_SECONDS = (15, 60)
RUN_STAGES = {'queued', 'collecting', 'collected', 'generating', 'verifying',
              'rendering', 'delivering', 'completed', 'partial', 'insufficient',
              'waiting', 'collection_failed', 'reminded', 'failed', 'missed', 'cancelled'}

def _valid_timezone(value):
    value = str(value or DEFAULT_TIMEZONE).strip()
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise StateConflict(f'不支持的时区：{value}')
    return value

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
from ..observability.trace_context import record_schedule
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


class CalendarTasks:
    def __init__(self, store, output_root, *, skills=None, catalog=None, runtime=None, conversations=None):
        self.conversations = conversations
        self.skills = skills
        self.runtime = runtime
        self.jobs = {}
        self.next_poll = {}
        self.store = store
        self.output_root = Path(output_root)
        self.notices = DesktopOutbox(store, 'calendar', self._prepare_notice, self._project_notice)
        self.library = ScheduleLibrary(store, self.output_root)
        self.catalog = dict(SOURCES if catalog is None else catalog)
        self.sources = report_sources(Path(store.path).parent, self.catalog)
        with store.session() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS calendar_plans (
                    id INTEGER PRIMARY KEY, spec TEXT NOT NULL, due REAL,
                    state TEXT NOT NULL DEFAULT 'active', creation_key TEXT UNIQUE NOT NULL, creation_digest TEXT,
                    hidden_at REAL
                );
                CREATE TABLE IF NOT EXISTS calendar_run_history (
                    plan_id INTEGER NOT NULL REFERENCES calendar_plans(id), due REAL NOT NULL,
                    attempt INTEGER NOT NULL, snapshot TEXT NOT NULL, PRIMARY KEY(plan_id,due,attempt)
                );
                CREATE TABLE IF NOT EXISTS calendar_state (
                    plan_id INTEGER PRIMARY KEY REFERENCES calendar_plans(id), data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS calendar_runs (
                    plan_id INTEGER NOT NULL REFERENCES calendar_plans(id), due REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', task_id INTEGER UNIQUE,
                    started REAL, finished REAL, extra_calls INTEGER NOT NULL DEFAULT 0, reason TEXT, delivery TEXT NOT NULL DEFAULT 'pending', files TEXT,
                    spec TEXT NOT NULL, queued_at REAL, request_key TEXT, notice TEXT NOT NULL DEFAULT 'not_requested',
                    wechat_status TEXT NOT NULL DEFAULT 'off', excerpt TEXT,
                    send_attempt INTEGER NOT NULL DEFAULT 0,
                    stage TEXT NOT NULL DEFAULT 'queued', attempt INTEGER NOT NULL DEFAULT 0,
                    retry_count INTEGER NOT NULL DEFAULT 0, next_retry_at REAL,
                    plan_revision TEXT NOT NULL, input_digest TEXT, output_digest TEXT,
                    failure_category TEXT, delivery_error TEXT,
                    PRIMARY KEY (plan_id, due)
                );
            ''')
            DesktopOutbox.install(db)
            self.library.install(db)
            if conversations is not None:
                db.execute("""CREATE TABLE IF NOT EXISTS calendar_conversations (
                    plan_id INTEGER PRIMARY KEY REFERENCES calendar_plans(id) ON DELETE CASCADE,
                    owner INTEGER NOT NULL REFERENCES main_conversation_sessions(id) ON DELETE CASCADE)""")
            db.execute('CREATE INDEX IF NOT EXISTS calendar_timeline ON calendar_runs(due,plan_id)')
            db.execute("""CREATE INDEX IF NOT EXISTS calendar_runnable ON calendar_runs(due,plan_id)
                          WHERE status IN ('pending','running')""")
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS calendar_manual_requests ON calendar_runs(request_key)')

    @staticmethod
    def _job(spec):
        return JobManifest.from_spec(spec)

    @staticmethod
    def _plan(row):
        return {'id': row['id'], 'due': row['due'], 'state': row['state'], 'spec': json.loads(row['spec']),
                'revision': sha256(row['spec'].encode()).hexdigest()}

    def existing_request(self, creation_key, digest):
        with self.store.session() as db:
            row = db.execute('SELECT * FROM calendar_plans WHERE creation_key=?', (creation_key,)).fetchone()
        if row is None:
            return None
        if row['creation_digest'] != digest:
            raise StateConflict('创建请求已用于不同的计划')
        return self._plan(row)

    def create(self, spec, due, creation_key, *, digest=None, owner=None):
        # A plan always carries one immutable Job Manifest. Scheduler fields and
        # execution fields are no longer inferred in the polling loop.
        manifest = self._job(spec)
        spec = dict(spec)
        spec.update(job_mode=manifest.mode, objective=manifest.objective,
                    success_contract=manifest.success, delivery=manifest.delivery)
        payload = json.dumps(spec, ensure_ascii=False, sort_keys=True)
        digest = digest or sha256(f'{due}\n{payload}'.encode()).hexdigest()
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            # Only depend on immutable, previously created plans. Cycles cannot be introduced.
            if parent := spec.get('after_plan'):
                if not db.execute("SELECT 1 FROM calendar_plans WHERE id=? AND state='active'", (parent,)).fetchone():
                    raise StateConflict('前置计划不存在或未启用')
            inserted = db.execute('INSERT OR IGNORE INTO calendar_plans(spec,due,creation_key,creation_digest) VALUES(?,?,?,?)',
                       (payload, due, creation_key, digest))
            row = db.execute('SELECT * FROM calendar_plans WHERE creation_key=?', (creation_key,)).fetchone()
            if row['creation_digest'] != digest:
                raise StateConflict('创建请求已用于不同的计划')
            if inserted.rowcount:
                if owner is not None:
                    self.conversations.require_main_session(owner, db=db)
                    db.execute('INSERT INTO calendar_conversations VALUES (?,?)', (row['id'],owner))
                record_schedule(db, row['id'], 'create', spec)
            return self._plan(row)

    def list(self):
        with self.store.session() as db:
            # One snapshot for the whole list, without loading reports or counting model calls.
            rows = db.execute("""SELECT p.*, r.due AS last_due, r.started, r.status, r.reason, r.delivery,
                    r.notice, r.wechat_status, r.stage, r.attempt, r.retry_count, r.next_retry_at,
                    r.failure_category, r.delivery_error, r.files IS NOT NULL AS has_files, r.queued_at, json_extract(r.spec,'$.daily_available') AS daily,
                    (SELECT MAX(m.due) FROM calendar_runs m WHERE m.plan_id=p.id AND m.status='missed') AS missed
                FROM calendar_plans p LEFT JOIN calendar_runs r ON r.plan_id=p.id AND r.due=(
                    SELECT MAX(h.due) FROM calendar_runs h WHERE h.plan_id=p.id)
                WHERE p.hidden_at IS NULL
                ORDER BY p.id DESC""")
            plans = []
            for row in rows:
                plan = self._plan(row)
                if row['last_due'] is not None:
                    plan['latest'] = {k: row[k] for k in ('started', 'status', 'reason', 'delivery', 'notice',
                                                          'queued_at', 'daily', 'wechat_status', 'stage', 'attempt',
                                                          'retry_count', 'next_retry_at', 'failure_category',
                                                          'delivery_error', 'has_files')} | {'due': row['last_due']}
                    plan['last_missed'] = row['missed']
                plans.append(plan)
            return plans

    def hide(self, plan_id):
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT state,hidden_at FROM calendar_plans WHERE id=?', (plan_id,)).fetchone()
            if row is None:
                raise StateConflict('定时任务不存在')
            if row['state'] != 'cancelled':
                raise StateConflict('只有已取消的定时任务可以归档')
            if row['hidden_at'] is None:
                db.execute('UPDATE calendar_plans SET hidden_at=? WHERE id=?', (time.time(), plan_id))
            return {'id': plan_id, 'hidden': True}

    def occurrences(self, plan_id=None, before=None, cursor_id=None, status=None, days=0, limit=30):
        # Keep the plan and timeline indexes seekable, including on deep pages.
        conditions = ['p.hidden_at IS NULL', 'r.due>=?']
        args = [time.time()-days*86400 if days else 0]
        if plan_id is not None:
            conditions.append('r.plan_id=?')
            args.append(plan_id)
        if status is not None:
            conditions.append('r.status=?')
            args.append(status)
        if before is not None:
            conditions.append('(r.due,r.plan_id)<(?,?)')
            args.extend((before, cursor_id))
        with self.store.session() as db:
            rows = db.execute("""SELECT r.plan_id,r.due,r.status,r.started,r.finished,r.reason,r.delivery,r.notice,
                       r.task_id, r.files, r.wechat_status, r.excerpt, r.stage, r.attempt, r.retry_count,
                       r.next_retry_at, r.failure_category, r.delivery_error, json_extract(r.spec,'$.title') AS title,
                       CASE WHEN r.status='reminded' THEN json_extract(r.spec,'$.objective') END AS reminder,
                       (SELECT MAX(id) FROM runtime_sessions WHERE task_id=r.task_id AND role='executor') AS session_id
                FROM calendar_runs r JOIN calendar_plans p ON p.id=r.plan_id
                WHERE """ + ' AND '.join(conditions) +
                ' ORDER BY r.due DESC,r.plan_id DESC LIMIT ?', (*args, limit+1)).fetchall()
        runs = []
        for row in rows[:limit]:
            run = dict(row)
            files = json.loads(run.pop('files') or '{}')
            run['documents'] = documents(self.output_root, files)
            runs.append(run)
        return {'runs': runs, 'more': len(rows) > limit}

    def history(self, plan_id):
        with self.store.session() as db:
            rows = db.execute("""SELECT r.plan_id,r.due,r.status,r.task_id,r.started,r.finished,r.reason,
                                      r.delivery,r.files,r.queued_at,r.notice,r.wechat_status,r.stage,r.attempt,
                                      r.retry_count,r.next_retry_at,r.failure_category,r.delivery_error,
                                      (SELECT COUNT(*) FROM runtime_model_calls c WHERE c.task_id=r.task_id) + r.extra_calls AS model_calls,
                                      COALESCE((SELECT t.tool_calls FROM runtime_tasks t WHERE t.id=r.task_id),0) AS tool_calls
                               FROM calendar_runs r WHERE plan_id=? ORDER BY due DESC""", (plan_id,)).fetchall()
            return [dict(row) | {'files': json.loads(row['files']) if row['files'] else None} for row in rows]

    def occurrence_offer(self, plan, action, now, *, today=False, text=None):
        """预览冻结到确定期次。手动立即运行不替代自然到期的那一期。"""
        if plan['state'] != 'active' or now >= plan['spec']['expires']:
            raise StateConflict('计划未启用或已过期。')
        number = plan['id']
        with self.store.session() as db:
            rows = db.execute("""SELECT * FROM calendar_runs WHERE plan_id=? AND request_key IS NULL
                AND (due>=? OR status IN ('pending','running')) ORDER BY due""", (number,
                datetime.fromtimestamp(now, SHANGHAI).replace(hour=0,minute=0,second=0,microsecond=0).timestamp())).fetchall()
        dates = {r['due']: r for r in rows}
        due = plan['due']
        if due is not None and due < plan['spec']['expires']:
            dates.setdefault(due, None)
        if today:
            day = datetime.fromtimestamp(now, SHANGHAI).date()
            dates = {d:r for d,r in dates.items() if datetime.fromtimestamp(d, SHANGHAI).date() == day}
            if due in dates and (following := self._calendar_next(plan['spec'], due)) is not None and (
                    following < plan['spec']['expires'] and datetime.fromtimestamp(following, SHANGHAI).date() == day):
                raise StateConflict('今天有多个期次，请明确具体时间。')
        else:
            dates = {d:r for d,r in dates.items() if d>now and (r is None or r['status']=='pending')}
            if dates:
                dates = {min(dates): dates[min(dates)]}
        if len(dates) != 1:
            raise StateConflict('没有唯一匹配的期次，请核对计划时间和记录。')
        due, row = next(iter(dates.items()))
        spec = json.loads(row['spec']) if row else plan['spec']
        if spec.get('source') or spec.get('skill') or spec.get('network') or spec.get('wechat_generation') or spec.get('tool_calls'):
            raise StateConflict('此期涉及额外授权，请在电脑端核对权限。')
        if action == 'redo':
            if not row or row['status'] not in ('reminded','completed','failed'):
                raise StateConflict('本期尚未结束或不可重做。')
        elif action not in ('skip','edit') or (row and (row['status'] != 'pending' or row['task_id'])):
            raise StateConflict('本期已开始或结束，未改动计划。')
        if action == 'edit' and (not text or not text.strip() or len(text)>4000):
            raise StateConflict('请提供本期完整的新内容。')
        return dict(due=due, previous=self._digest(dict(row)) if row else None, text=text,
                    title=spec['title'], cursor=plan['due'])

    def apply_occurrence(self, plan, action, offer, now):
        number, due = plan['id'], offer['due']
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT * FROM calendar_plans WHERE id=?', (number,)).fetchone()
            if (not current or current['state']!='active' or self._plan(current)['revision']!=plan['revision']
                    or current['due']!=offer['cursor']):
                raise StateConflict('计划已变化，请重新核对。')
            row = db.execute('SELECT * FROM calendar_runs WHERE plan_id=? AND due=?',(number,due)).fetchone()
            if (self._digest(dict(row)) if row else None) != offer['previous'] or (not row and due!=current['due']):
                raise StateConflict('本期状态已变化，请重新核对。')
            spec = json.loads(row['spec'] if row else current['spec'])
            if max(now,due)>=spec['expires']:
                raise StateConflict('本期授权已过期。')
            if action == 'redo':
                if row and row['task_id'] and db.execute('SELECT count(*) FROM runtime_model_calls WHERE task_id=?',
                        (row['task_id'],)).fetchone()[0]+row['extra_calls']>=spec['model_calls']:
                    raise StateConflict('本期模型额度已用完，未重做。')
                if not row or row['status'] not in ('reminded','completed','failed'):
                    raise StateConflict('本期无法重做。')
                db.execute('INSERT OR IGNORE INTO calendar_run_history VALUES (?,?,?,?)',
                           (number,due,row['attempt'],json.dumps(dict(row),ensure_ascii=False)))
                db.execute("""UPDATE calendar_runs SET status='pending',stage='queued',queued_at=?,reason='manual_retry',
                    started=NULL,finished=NULL,files=NULL,delivery='pending',notice='not_requested',excerpt=NULL,
                    next_retry_at=NULL,failure_category=NULL,delivery_error=NULL,output_digest=NULL
                    WHERE plan_id=? AND due=?""", (now,number,due))
            else:
                if action not in ('edit','skip') or (row and row['status']!='pending'):
                    raise StateConflict('本期已开始或结束。')
                if action=='edit':
                    spec.update(objective=offer['text'],title=offer['text'][:120])
                payload = json.dumps(spec, ensure_ascii=False, sort_keys=True)
                # 提前固定的期次仍由原调度器认领，不移动模板时钟，不提前执行。
                if not row:
                    db.execute('INSERT INTO calendar_runs(plan_id,due,spec,plan_revision) VALUES(?,?,?,?)',
                               (number,due,payload,plan['revision']))
                if action=='skip':
                    if due == current['due']:
                        db.execute('UPDATE calendar_plans SET due=? WHERE id=?',
                                   (self._calendar_next(plan['spec'],due),number))
                    db.execute("""UPDATE calendar_runs SET status='cancelled',stage='cancelled',reason='user_skipped',
                        delivery='not_delivered',finished=? WHERE plan_id=? AND due=?""", (now,number,due))
                else:
                    db.execute('UPDATE calendar_runs SET spec=? WHERE plan_id=? AND due=?',(payload,number,due))
            record_schedule(db,number,'update',[f'occurrence:{due}',action])

    def retry_notification(self, plan_id, due, generation):
        with self.store.session() as db:
            if not generation or not db.execute("""UPDATE calendar_runs SET wechat_status='pending'
                    WHERE plan_id=? AND due=? AND wechat_status='failed'
                    AND json_extract(spec,'$.wechat_generation')=? AND json_extract(spec,'$.expires')>unixepoch()
                    AND EXISTS(SELECT 1 FROM calendar_plans p WHERE p.id=plan_id AND p.state='active'
                               AND json_extract(p.spec,'$.wechat_generation')=?)""", (plan_id,due,generation,generation)).rowcount:
                raise StateConflict('只能重发已明确失败且授权仍有效的通知')
            record_schedule(db, plan_id, 'retry', ['wechat_status'])
        return {'status':'pending'}

    def control(self, plan_id, action):
        target = {'pause': 'paused', 'resume': 'active', 'cancel': 'cancelled'}[action]
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM calendar_plans WHERE id=?', (plan_id,)).fetchone()
            if row is None:
                raise StateConflict('找不到可管理的定时任务')
            # 控制操作需要幂等：重复取消、重复暂停或重复恢复都返回当前状态，
            # 避免网络重试让用户看到“找不到任务”或重复写入副作用。
            if row['state'] == target:
                if target == 'cancelled':
                    db.execute("UPDATE calendar_runs SET status='cancelled', reason='plan_cancelled', delivery='not_delivered' "
                               "WHERE plan_id=? AND status='pending'", (plan_id,))
                return self._plan(row)
            if row['state'] == 'cancelled':
                raise StateConflict('这个定时任务已经取消，不能恢复；请重新创建计划')
            if target == 'active' and json.loads(row['spec'])['expires'] <= datetime.now(timezone.utc).timestamp():
                raise StateConflict('计划授权已过期，请重新确认并创建新计划')
            row = db.execute('UPDATE calendar_plans SET state=? WHERE id=? RETURNING *',
                             (target, plan_id)).fetchone()
            record_schedule(db, plan_id, action, ['state'])
            if target == 'cancelled':
                # 取消未来轮次，保留已经完成或正在执行的历史/运行记录。
                db.execute('DELETE FROM calendar_state WHERE plan_id=?', (plan_id,))
                db.execute("UPDATE calendar_runs SET status='cancelled', reason='plan_cancelled', delivery='not_delivered' "
                           "WHERE plan_id=? AND status='pending'", (plan_id,))
            return self._plan(row)

    def editable(self, plan_id):
        with self.store.session() as db:
            row = db.execute('SELECT * FROM calendar_plans WHERE id=?', (plan_id,)).fetchone()
            if row is None or row['state'] == 'cancelled':
                raise StateConflict('找不到可修改的定时任务')
            return self._plan(row)

    def change(self, original, spec, due):
        # Skill validation can take time. Never overwrite a concurrent edit or tick.
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM calendar_plans WHERE id=?', (original['id'],)).fetchone()
            if row is None or self._plan(row) != original:
                raise StateConflict('计划已更新，请重新打开设置。')
            if due != original['due'] and db.execute("""SELECT 1 FROM calendar_runs WHERE plan_id=?
                    AND due=? AND status='pending'""", (original['id'],original['due'])).fetchone():
                raise StateConflict('下一期已单独安排，请等该期结束后再调整时间。')
            if original['spec'].get('skill') != spec.get('skill'):
                if db.execute("SELECT 1 FROM calendar_runs WHERE plan_id=? AND status IN ('pending','running')",
                              (original['id'],)).fetchone():
                    raise StateConflict('请等当前轮次结束后再更换能力')
                db.execute('DELETE FROM calendar_state WHERE plan_id=?', (original['id'],))
            row = db.execute('UPDATE calendar_plans SET due=?, spec=? WHERE id=? RETURNING *',
                             (due, json.dumps(spec, ensure_ascii=False, sort_keys=True), original['id'])).fetchone()
            old = original['spec']
            record_schedule(db, row['id'], 'update', [k for k in old.keys() | spec.keys() if old.get(k) != spec.get(k)])
            return self._plan(row)

    @classmethod
    def prepare_rule(cls, rule, now):
        mode = rule['schedule_mode']
        zone = _valid_timezone(rule['timezone'])
        spec = {'schedule_mode': mode, 'timezone': zone}
        if (count := rule.get('repeat_count')) is not None:
            if mode != 'interval' or type(count) is not int or not 1 <= count <= 9999:
                raise StateConflict('请为间隔计划指定有效的执行次数。')
            spec['repeat_count'] = count
        if rule.get('schedule_weekdays') is not None and rule.get('schedule_weekday') is not None:
            raise StateConflict('请只指定一组重复星期')
        if mode in {'daily', 'weekly', 'weekdays', 'monthly'}:
            if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', rule.get('schedule_time') or ''):
                raise StateConflict('请填写执行时间')
            spec['schedule_time'] = rule['schedule_time']
            if mode == 'weekly':
                days = rule.get('schedule_weekdays')
                if days is None and rule.get('schedule_weekday') is not None:
                    days = [rule['schedule_weekday']]
                if not days or any(type(day) is not int or not 0 <= day <= 6 for day in days):
                    raise StateConflict('请选择执行星期')
                days = sorted(set(days))
                if len(days) == 1:
                    spec['schedule_weekday'] = days[0]
                else:
                    spec['schedule_weekdays'] = days
            if mode == 'monthly':
                if not rule.get('schedule_day'):
                    raise StateConflict('请选择每月执行日期')
                spec['schedule_day'] = rule['schedule_day']
            return spec, cls._calendar_next(spec, now)
        start = rule.get('start_at')
        if start is None:
            raise StateConflict('请填写起始时间或指定日期时间')
        if start.tzinfo is None:
            local = start.replace(tzinfo=ZoneInfo(zone))
            if datetime.fromtimestamp(local.timestamp(), local.tzinfo).replace(tzinfo=None) != start:
                raise StateConflict('所选时区没有这个本地时间，请重新选择')
            start = local
        spec['start_at'] = start.timestamp()
        if mode == 'interval':
            if not rule.get('repeat_seconds'):
                raise StateConflict('请设置执行周期')
            spec['repeat_seconds'] = rule['repeat_seconds']
        due = cls._calendar_next(spec, now)
        if due is None:
            raise StateConflict('指定日期时间必须晚于现在')
        return spec, due

    def run_now(self, plan_id, now, request_key):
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
            existing = db.execute("""SELECT plan_id,due,status FROM calendar_runs
                                      WHERE plan_id=? AND due<=? AND status IN ('pending','running') ORDER BY due LIMIT 1""", (plan_id,now)).fetchone()
            if existing is not None:
                return dict(existing)
            due = now
            db.execute("INSERT INTO calendar_runs(plan_id,due,spec,queued_at,request_key,stage,plan_revision) VALUES(?,?,?,?,?,'queued',?)",
                       (plan_id, due, row['spec'], now, request_key, plan['revision']))
            record_schedule(db, plan_id, 'run', ['request_key'])
            return dict(db.execute('SELECT plan_id,due,status FROM calendar_runs WHERE plan_id=? AND due=?',
                                   (plan_id, due)).fetchone())

    @staticmethod
    def _calendar_next(spec, after):
        """Return the next wall-clock occurrence for a calendar rule."""
        mode = spec.get('schedule_mode', 'interval')
        if mode not in {'daily', 'weekly', 'weekdays', 'monthly'}:
            repeat = int(spec.get('repeat_seconds') or 0)
            anchor = spec.get('start_at', after)
            if anchor > after:
                return anchor
            if not repeat:
                return None
            index = math.floor((after - anchor) / repeat) + 1
            if index >= spec.get('repeat_count', math.inf):
                return None
            return anchor + index * repeat
        clock = spec.get('schedule_time') or '09:00'
        hour, minute = (int(part) for part in clock.split(':', 1))
        zone = ZoneInfo(spec.get('timezone') or DEFAULT_TIMEZONE)
        current = datetime.fromtimestamp(after, zone)
        candidate = current.replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)
        days = spec.get('schedule_weekdays') or [spec.get('schedule_weekday')]
        # Use the first fold only; skip missing dates and DST gaps, never roll forward.
        for _ in range(370):
            if ((mode != 'weekly' or candidate.weekday() in days)
                    and (mode != 'weekdays' or candidate.weekday() < 5)
                    and (mode != 'monthly' or candidate.day == spec['schedule_day'])
                    and candidate.timestamp() > after
                    and datetime.fromtimestamp(candidate.timestamp(), zone) == candidate):
                return candidate.timestamp()
            candidate += timedelta(days=1)
        raise StateConflict('无法计算下一次执行时间')

    @classmethod
    def upcoming(cls, spec, due):
        result = []
        while due is not None and len(result) < 3 and due < spec.get('expires', math.inf):
            result.append(due)
            due = cls._calendar_next(spec, due)
        return result

    def _enqueue(self, now):
        with self.store.session() as db:
            # 空轮询不抢写锁；预查只用于跳过本轮，实际推进仍在事务内重新核对。
            if not db.execute("""SELECT 1 FROM calendar_plans WHERE state='active' AND due<=?1
                    UNION ALL SELECT 1 FROM calendar_runs WHERE status IN ('pending','running')
                    AND due<=?1 LIMIT 1""", (now,)).fetchone():
                return []
            db.execute('BEGIN IMMEDIATE')
            plans = db.execute("SELECT * FROM calendar_plans WHERE state='active' AND due<=?", (now,)).fetchall()
            for raw in plans:
                plan = self._plan(raw)
                due, spec = plan['due'], plan['spec']
                repeat = spec.get('repeat_seconds')
                if due >= spec['expires']:
                    db.execute("UPDATE calendar_plans SET due=NULL, state='paused' WHERE id=?", (plan['id'],))
                    continue
                # Coalesce a long offline gap. Calendar rules advance by wall-clock
                # occurrences; interval rules retain their fixed-second cadence.
                if spec.get('schedule_mode') in {'daily', 'weekly', 'weekdays', 'monthly'}:
                    newest = due
                    cursor = due
                    while True:
                        candidate = self._calendar_next(spec, cursor)
                        if candidate is None or candidate > now or candidate >= spec['expires']:
                            break
                        newest, cursor = candidate, candidate
                else:
                    newest = due + int((now - due) // repeat) * repeat if repeat else due
                    # 离线合并也不能越过最后一期；授权截止时间仅限制执行，不能代替期次上限。
                    if spec.get('repeat_count'):
                        newest = min(newest, spec['start_at'] + (spec['repeat_count'] - 1) * repeat)
                    if repeat and newest >= spec['expires'] and due < spec['expires']:
                        newest = due + ((math.nextafter(spec['expires'], -math.inf) - due) // repeat) * repeat
                if newest > due:
                    db.execute("INSERT OR IGNORE INTO calendar_runs(plan_id,due,status,reason,spec,delivery,stage,plan_revision,failure_category) VALUES(?,?,'missed',?,?,'not_delivered','missed',?,?)",
                               (plan['id'], due, 'offline_occurrences_coalesced', raw['spec'], plan['revision'],
                                'offline_occurrences_coalesced'))
                db.execute("INSERT OR IGNORE INTO calendar_runs(plan_id,due,spec,stage,plan_revision) VALUES(?,?,?,'queued',?)",
                           (plan['id'], newest, raw['spec'], plan['revision']))
                next_due = self._calendar_next(spec, newest)
                db.execute('UPDATE calendar_plans SET due=? WHERE id=?', (next_due, plan['id']))
            return [dict(row) for row in db.execute('''SELECT r.*, p.state FROM calendar_runs r
                JOIN calendar_plans p ON p.id=r.plan_id
                WHERE r.status IN ('pending','running') AND r.due<=? ORDER BY r.due, r.plan_id''', (now,))]

    def _finish(self, db, row, status, reason=None, *, delivery='not_delivered', files=None, started=None,
                finished=None, excerpt=None, failure_category=None, output_digest=None):
        spec = json.loads(row['spec'])
        notify = spec.get('wechat_generation') and status in ('completed','partial','reminded')
        stage = status if status in RUN_STAGES else ('failed' if status else row['stage'])
        failure_category = failure_category or (reason if status in {'failed', 'missed'} else None)
        saved = db.execute("""UPDATE calendar_runs SET attempt=attempt+CASE WHEN ?='reminded' THEN 1 ELSE 0 END,
            status=?,reason=?,delivery=?,files=?,started=COALESCE(started,?),
            finished=?,excerpt=?,wechat_status=?,stage=?,next_retry_at=NULL,failure_category=?,output_digest=?,delivery_error=NULL
            WHERE plan_id=? AND due=? AND status=? AND spec=? AND attempt=?""",
            (status, status, reason, delivery, json.dumps(files, ensure_ascii=False) if files else None, started, finished,
             ' '.join((excerpt or '').split())[:240], 'pending' if notify else 'off', stage, failure_category,
             output_digest, row['plan_id'], row['due'], row['status'], row['spec'], row['attempt'])).rowcount

        if saved and (files or status in ('reminded', 'failed')):
            reference = dict(plan=row['plan_id'], due=row['due'], attempt=row['attempt'] + int(status == 'reminded'),
                             finished=finished, status=status)
            expires = min(spec.get('expires') or 0, (finished or time.time()) + (spec.get('window') or 0))
            if DesktopOutbox.enqueue(db, 'calendar', reference, expires):
                self._project_notice(db, reference, 'pending', 0)
        if saved and self.conversations is not None:
            owner = db.execute('SELECT owner FROM calendar_conversations WHERE plan_id=?', (row['plan_id'],)).fetchone()
            if owner:
                when = datetime.fromtimestamp(row['due'], SHANGHAI)
                # 定时执行不另调模型，不把产物或运行细节带入总会话。提醒保留原话。
                title = spec.get('title') or '定时任务'
                outcome = {'completed':'这期已完成。', 'partial':'这期只完成了一部分，请核对执行记录。',
                           'missed':'这期错过了执行时间。', 'cancelled':'这期已取消。',
                           'failed':'这期没能完成，请查看执行记录。', 'insufficient':'这期的证据不足。',
                           'collection_failed':'这期没有取到所需资料。', 'waiting':'还在等可供比较的基线。',
                           'empty':'这期没有可交付的内容。'}.get(status, '这期有新记录。')
                body = spec['objective'] if status == 'reminded' else f'{title}：{outcome}'
                text = f'{when:%m-%d %H:%M} 北京时间 · {body}'
                self.conversations.record_calendar_notice(db, owner['owner'], text)
        return saved

    def _stage(self, row, stage, *, reason=None, input_digest=None, output_digest=None,
               failure_category=None, attempt=None, next_retry_at=None):
        """Persist a stage transition before doing the side effect."""
        if stage not in RUN_STAGES:
            raise ValueError(f'unknown scheduled stage: {stage}')
        with self.store.session() as db:
            db.execute("""UPDATE calendar_runs SET stage=?,reason=COALESCE(?,reason),
                input_digest=COALESCE(?,input_digest),output_digest=COALESCE(?,output_digest),
                failure_category=COALESCE(?,failure_category),attempt=COALESCE(?,attempt),next_retry_at=?
                WHERE plan_id=? AND due=? AND status IN ('pending','running')""",
                       (stage, reason, input_digest, output_digest, failure_category, attempt,
                        next_retry_at, row['plan_id'], row['due']))
        if self.runtime is not None and row['task_id']:
            try:
                session = self.runtime.latest_session(row['task_id'])
                if session:
                    self.runtime.event(row['task_id'], session['id'], 'scheduled_stage',
                                       {'stage': stage, 'attempt': attempt or row['attempt'] or 0,
                                        'failure_category': failure_category})
            except (KeyError, OSError, sqlite3.Error, ValueError):
                pass

    def _retry_transient(self, row, category, *, now, reason):
        """Schedule a bounded retry without changing the occurrence identity."""
        retries = int(row['retry_count'] or 0)
        if retries >= MAX_RUN_RETRIES:
            return False
        delay = RETRY_BACKOFF_SECONDS[min(retries, len(RETRY_BACKOFF_SECONDS) - 1)]
        with self.store.session() as db:
            changed = db.execute("""UPDATE calendar_runs SET status='pending',reason=?,stage='queued',
                retry_count=retry_count+1,attempt=attempt+1,next_retry_at=?,failure_category=?,task_id=NULL,
                started=NULL,finished=NULL,delivery='pending',files=NULL,delivery_error=NULL
                WHERE plan_id=? AND due=? AND status IN ('pending','running')""",
                (reason, now + delay, category, row['plan_id'], row['due'])).rowcount
        return bool(changed)

    @staticmethod
    def _digest(value):
        if isinstance(value, bytes):
            return sha256(value).hexdigest()
        if isinstance(value, str):
            return sha256(value.encode()).hexdigest()
        return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()

    @staticmethod
    def _project_notice(db, ref, status, attempt):
        db.execute("""UPDATE calendar_runs SET notice=:notice WHERE plan_id=:plan AND due=:due
            AND attempt=:attempt AND finished IS :finished AND status=:status""", dict(ref, notice=status))

    @staticmethod
    def _prepare_notice(db, ref, now, attempt):
        row = db.execute("""SELECT r.spec,r.reason,r.delivery,p.spec AS current_spec FROM calendar_runs r
            JOIN calendar_plans p ON p.id=r.plan_id AND p.state='active' AND p.hidden_at IS NULL
            WHERE r.plan_id=:plan AND r.due=:due AND r.attempt=:attempt
            AND r.finished IS :finished AND r.status=:status""", ref).fetchone()
        if not row or json.loads(row['current_spec'])['expires'] <= now:
            return None
        if ref['status'] == 'reminded':
            title = '定时提醒（已延迟）' if row['reason'] == 'delayed' else '定时提醒'
        else:
            suffix = {'completed': '已保存', 'partial': '已部分生成', 'failed': '执行失败',
                      'insufficient': '证据不足，已保存说明', 'waiting': '等待基线，已保存说明',
                      'collection_failed': '采集失败，已保存说明', 'empty': '无可交付内容，已保存说明'}
            outcome = '交付待核对' if row['delivery'] == 'unknown' else suffix.get(ref['status'], '已记录')
            title = json.loads(row['spec'])['title'] + outcome
        return ref['plan'], title

    def _source_grant(self, name, now, *, sampling=False):
        entry = self.catalog.get(name)
        if entry is None:
            return None
        with self.store.session() as db:
            return db.execute("""SELECT json_extract(spec,'$.sampling') FROM calendar_plans p WHERE state='active'
                AND json_extract(spec,'$.source')=? AND json_extract(spec,'$.expires')>?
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
            if self.source_authorized(key, now):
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

            collection = Collection(lambda at: self.source_authorized(key, at), binding, execute)
            delay = await source.poll(collection, now)
            if not isinstance(delay, (int, float)) or not math.isfinite(delay) or delay < 0:
                raise ValueError('无效采集间隔')
        except (StateConflict, SandboxError, sqlite3.Error, OSError, ValueError, KeyError, RecursionError):
            delay = 60
        self.next_poll[key] = now + delay

    @staticmethod
    def _ready(db, parent, due):
        day = datetime.fromtimestamp(due, SHANGHAI).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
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

    async def _script(self, row, spec, now, source=None, inputs=None):
        plan_id, due = row['plan_id'], row['due']
        end = min(spec['expires'], now + spec['time_limit'], (row['queued_at'] or due) + spec['window'])

        def authorized():
            with self.store.session() as db:
                return time.time() < end and db.execute("""SELECT 1 FROM calendar_plans p JOIN calendar_runs r
                    ON r.plan_id=p.id WHERE p.id=? AND p.state='active' AND r.due=? AND r.status='pending'""",
                    (plan_id, due)).fetchone() is not None

        try:
            if not authorized():
                return
            if source:
                self._stage(row, 'collecting')
                async with asyncio.timeout(max(0, end - time.time())):
                    result = await self.skills.execute(spec['transform'], inputs['payload'], authorized)
                spec['inputs'] = source.transform_result(spec, inputs, result)
                if not isinstance(spec['inputs'], dict) or 'payload' in spec['inputs']:
                    raise ValueError('数据转换未返回最终输入')
                json.dumps(spec['inputs'], allow_nan=False)
                self._stage(row, 'collected', input_digest=self._digest(spec['inputs']))
                if authorized():
                    with self.store.session() as db:
                        db.execute("UPDATE calendar_runs SET spec=? WHERE plan_id=? AND due=? AND status='pending'",
                                   (json.dumps(spec), plan_id, due))
                return
            with self.store.session() as db:
                state = db.execute('SELECT data FROM calendar_state WHERE plan_id=?', (plan_id,)).fetchone()
            self._stage(row, 'generating')
            payload = dict(text=spec['objective'], due=due, state=json.loads(state[0]) if state else None)
            async with asyncio.timeout(max(0, end - time.time())):
                result = await self.skills.execute(spec['skill'], payload, authorized)
            body = result['markdown']
            if not isinstance(body, str) or not body.strip() or not authorized():
                raise ValueError('缺少有效结果或授权')
            self._stage(row, 'verifying', output_digest=self._digest(body))
            target = self.output_root / 'scheduled' / str(plan_id) / f'{due:.6f}'
            self._stage(row, 'rendering')
            files = None
            with self.store.session() as db:
                db.execute('BEGIN IMMEDIATE')
                if not authorized():
                    return
                files = self._save_report(target, body, spec['title'])
                if 'state' in result:
                    db.execute('INSERT OR REPLACE INTO calendar_state VALUES(?,?)', (plan_id, json.dumps(result['state'])))
                self._finish(db, row, 'completed', started=now, finished=time.time(), delivery='local', files=files, excerpt=body)
            self._stage(row, 'delivering', output_digest=self._digest(files))
        except (TimeoutError, StateConflict, SandboxError, ValueError, TypeError, IndexError, OSError, KeyError, RecursionError, sqlite3.Error):
            with self.store.session() as db:
                self._finish(db, row, 'failed', 'script_failed', started=now, finished=time.time())
            return
        try:
            self._record_unified_delivery(row, files, status='completed')
        except (KeyError, OSError, sqlite3.Error, ValueError):
            pass

    def _admit_pending(self, row, spec, now, *, reminder):
        """逐期短事务复查领取快照。纯提醒在同一事务结束，不占用前台事件循环。"""
        key = (row['plan_id'], row['due'])
        with self.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute("""SELECT p.state, r.reason FROM calendar_runs r
                JOIN calendar_plans p ON p.id=r.plan_id WHERE r.plan_id=? AND r.due=?
                AND r.status='pending' AND r.spec=? AND r.attempt=? AND r.next_retry_at IS ?""",
                (*key, row['spec'], row['attempt'], row['next_retry_at'])).fetchone()
            if not current:
                return False
            if now >= spec['expires']:
                self._finish(db, row, 'missed', 'authorization_expired', finished=now)
                db.execute("UPDATE calendar_plans SET state='paused' WHERE id=? AND state='active'", (row['plan_id'],))
                return False
            elapsed = now - (row['queued_at'] or row['due'])
            if elapsed >= spec['window']:
                reason = 'window_elapsed_waiting_for_budget' if current['reason'] == 'waiting_for_budget' else 'window_elapsed'
                self._finish(db, row, 'missed', reason, finished=now)
                return False
            if current['state'] != 'active':
                return False
            # 恢复中的旧轮次、退避中的重试也占用同一计划的执行资格。
            waiting = None
            if db.execute("""SELECT 1 FROM calendar_runs WHERE plan_id=? AND
                    (status='running' OR (status='pending' AND due<?)) LIMIT 1""", key).fetchone():
                waiting = 'waiting_for_previous_occurrence'
            elif (parent := spec.get('after_plan')) and not self._ready(db, parent, row['due']):
                waiting = 'waiting_for_parent'
            if waiting != current['reason'] and (waiting or current['reason'] in (
                    'waiting_for_previous_occurrence', 'waiting_for_parent')):
                db.execute('UPDATE calendar_runs SET reason=? WHERE plan_id=? AND due=?', (waiting, *key))
            if waiting:
                return False
            if reminder:
                self._finish(db, row, 'reminded', 'delayed' if elapsed >= 60 else None,
                             delivery='local', started=now, finished=now)
                return False
            return True

    async def tick(self, runtime, now, *, free, validate_model, notify=None):
        await self._execute_due(runtime, now, free=free, validate_model=validate_model)
        if notify is not None:
            self.notices.dispatch(notify)

    async def _execute_due(self, runtime, now, *, free, validate_model):
        if self.skills is not None:
            self._poll_sources(now)
        for row in await supervised_thread(self._enqueue, now):
            spec = json.loads(row['spec'])
            try:
                manifest = self._job(spec)
            except ValueError:
                with self.store.session() as db:
                    self._finish(db, row, 'failed', 'invalid_job_manifest', finished=now,
                                 failure_category='contract_invalid')
                continue
            if row['next_retry_at'] and now < row['next_retry_at']:
                continue
            key = manifest.source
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
                    # 服务重启或调度器短暂中断后恢复原 Runtime attempt，
                    # 不把“没有内存中的 asyncio job”误判成模型失败。
                    if not expired and row['state'] == 'active' and hasattr(runtime, 'resume_calendar'):
                        try:
                            validate_model(spec['model'])
                            resumed = runtime.resume_calendar(row['task_id'], row['plan_id'], row['due'], row['attempt'])
                        except (StateConflict, KeyError, OSError, sqlite3.Error, ValueError):
                            resumed = False
                        if resumed:
                            self._stage(row, 'generating', reason='runtime_resumed')
                            continue
                    session = runtime.runtime.latest_session(row['task_id'])
                    runtime.runtime.finish(row['task_id'], session['id'], 'interrupted', reason='service_stopped')
                    task = runtime.runtime.task(row['task_id'])
                ok = task['status'] == 'completed'
                reason = None if ok else (task.get('reason') or task['status'])
                try:
                    self._record_task_step(row, 'running')
                except (KeyError, OSError, sqlite3.Error, ValueError):
                    pass
                status = 'completed' if ok else 'failed'
                if ok:
                    self._stage(row, 'verifying')
                files = results = None
                result_status = None
                if source or ok:
                    session = runtime.runtime.latest_session(row['task_id'])
                    reply = runtime.runtime.last_reply(session['id']) if ok else ''
                    try:
                        self._stage(row, 'rendering')
                        pages = self._read_sources(session['id'])
                        if not source or manifest.mode in {'answer', 'action'}:
                            target = self.output_root / 'scheduled' / str(row['plan_id']) / f"{row['due']:.6f}"
                            if row['attempt'] > 1:
                                target /= f"attempt-{row['attempt']}"
                            result_status, reply = evaluate_answer(manifest, reply)
                            if result_status != 'completed':
                                status, reason = result_status, 'empty_result'
                                partial = False
                            else:
                                files = self._save_report(target, reply, spec['title'])
                                partial = False
                        else:
                            files, partial, results = self._task_report(row, spec, reply, pages)
                    except (ValueError, TypeError, KeyError, RecursionError):
                        status, reason = 'failed', 'source_failed'
                    except OSError:
                        status, reason = 'failed', 'report_save_failed'
                    else:
                        report_status = results.get('report', (None,))[0] if results else None
                        if isinstance(report_status, str):
                            status = report_status
                        elif isinstance(result_status, str):
                            status = result_status
                        else:
                            status = 'partial' if partial else 'completed'
                if files:
                    self._stage(row, 'delivering', output_digest=self._digest(files))
                with self.store.session() as db:
                    saved = self._finish(db, row, status, reason,
                                         delivery='local' if files else 'not_delivered',
                                         files=files, finished=now,
                                         excerpt=(results['report'][1] if results else reply) if files else None)
                if saved and files:
                    artifact = None
                    try:
                        artifact = self._record_unified_delivery(row, files, status=status)
                        self._record_task_step(row, 'completed', detail=artifact)
                    except (KeyError, OSError, sqlite3.Error, ValueError) as error:
                        # 业务产物已经落盘，但统一账本失败时不能伪造“已交付”。
                        with self.store.session() as db:
                            db.execute("UPDATE calendar_runs SET delivery='unknown', reason='delivery_record_failed', delivery_error=?, failure_category='delivery_unknown' WHERE plan_id=? AND due=?",
                                       (str(error)[:240], row['plan_id'], row['due']))
                continue
            plain_reminder = manifest.mode == 'reminder' and not (spec.get('skill') or spec.get('transform'))
            if not await supervised_thread(self._admit_pending, row, spec, now, reminder=plain_reminder):
                continue
            binding = spec.get('skill')
            if (binding or spec.get('transform')) and self.skills is None:
                with self.store.session() as db:
                    self._finish(db, row, 'failed', 'skill_unavailable', finished=now)
                continue
            if binding:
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
                    self._start_job(row['plan_id'], self._script(row, spec, now))
                continue
            if manifest.mode == 'reminder':
                await supervised_thread(self._admit_pending, row, spec, now, reminder=True)
                continue
            if source:
                if row['plan_id'] in self.jobs:
                    continue
                try:
                    self._stage(row, 'collecting')
                    inputs = spec['inputs'] if 'inputs' in spec else source.prepare(spec, row['due'], now)
                    if inputs is not None:
                        if not isinstance(inputs, dict):
                            raise ValueError('数据源需要返回 JSON 对象')
                        json.dumps(inputs, allow_nan=False)
                except (OSError, sqlite3.OperationalError):
                    if self._retry_transient(row, 'transient_network', now=now, reason='retry_scheduled'):
                        continue
                    with self.store.session() as db:
                        self._finish(db, row, 'failed', 'source_failed', finished=now,
                                     failure_category='transient_network')
                    continue
                except (ValueError, TypeError, KeyError, RecursionError, sqlite3.Error):
                    with self.store.session() as db:
                        self._finish(db, row, 'failed', 'source_failed', finished=now,
                                     failure_category='contract_invalid')
                    continue
                if inputs and 'payload' in inputs and spec.get('transform') and 'missing' not in inputs:
                    self._start_job(row['plan_id'], self._script(row, spec, now, source, inputs))
                    continue
                if inputs is None:
                    if row['reason'] != 'waiting_for_source':
                        with self.store.session() as db:
                            db.execute("UPDATE calendar_runs SET reason='waiting_for_source' "
                                       "WHERE plan_id=? AND due=? AND status='pending'", (row['plan_id'], row['due']))
                    continue
                spec['inputs'] = inputs
                self._stage(row, 'collected', input_digest=self._digest(inputs))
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
                        report_status = results['report'][0]
                        # Preserve the renderer's explicit state. A missing baseline,
                        # collection failure and insufficient evidence are not the same
                        # outcome and must remain distinguishable in calendar history.
                        with self.store.session() as db:
                            saved = self._finish(db, row, report_status, delivery='local', files=files,
                                                 started=now, finished=now, excerpt=results['report'][1])
                        if saved:
                            try:
                                self._record_unified_delivery(row, files, status=report_status)
                            except (KeyError, OSError, sqlite3.Error, ValueError):
                                pass
                    continue
            budget = self.store.automatic_usage()
            # None means no daily automatic limit, not zero capacity. A missing
            # limit must allow execution; only an explicit exhausted limit waits.
            if budget['limit'] is not None and budget['used'] >= budget['limit']:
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
                self._stage(row, 'generating')
                base_prompt = await asyncio.to_thread(model_request, self.skills, spec, source, entry,
                                                      spec.get('inputs'))
                prompt = prepare_agent_prompt(manifest, base_prompt)
            except (StateConflict, ValueError, OSError, KeyError):
                with self.store.session() as db:
                    self._finish(db, row, 'failed', 'skill_unavailable', finished=now)
                continue
            expiry = datetime.fromtimestamp(min(spec['expires'], now + spec['time_limit']), timezone.utc)
            permission = PermissionBroker()
            permission.authorize({'network.read'} if spec['network'] else set(), expires_at=expiry)

            def record(db, task_id, _session_id, _message_id):
                count = db.execute('''UPDATE calendar_runs SET status='running',task_id=?,started=?,spec=?,reason=NULL,
                    stage='generating',attempt=attempt+1,next_retry_at=NULL,failure_category=NULL
                    WHERE plan_id=? AND due=? AND status='pending' AND spec=? AND attempt=? AND EXISTS(
                        SELECT 1 FROM calendar_plans WHERE id=? AND state='active')''',
                    (task_id, now, json.dumps(spec), row['plan_id'], row['due'], row['spec'], row['attempt'], row['plan_id'])).rowcount
                if not count:
                    raise StateConflict('本期已处理或计划已暂停')

            try:
                if row['task_id'] is not None:
                    runtime.retry_calendar(row['task_id'], record)
                    free = False
                    continue
                await runtime.submit(prompt, admission=ExecutionAdmission.system('submit'), goal=spec['title'], mode='background', model_selection=selection,
                                     model_call_limit=spec['model_calls'], tool_call_limit=spec['tool_calls'],
                                     calendar_permission=permission, record_input=record,
                                     notify_completion=False)
            except StateConflict:
                if row['task_id'] is not None:
                    with self.store.session() as db:
                        self._finish(db,row,'failed','retry_unavailable',finished=now)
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

    _ai_module = staticmethod(verify_articles)

    def _record_task_step(self, row, status, *, detail=None):
        if self.runtime is None or not row['task_id']:
            return None
        session = self.runtime.latest_session(row['task_id'])
        if not session:
            return None
        attempt_id = session.get('attempt_id')
        key = 'scheduled_report'
        if status == 'running':
            return self.runtime.start_task_step(row['task_id'], key, '生成定时任务产物',
                                                step_order=1, attempt_id=attempt_id,
                                                data_version=str(row['due']))
        if status == 'completed':
            return self.runtime.complete_task_step(row['task_id'], key, attempt_id=attempt_id,
                                                   artifact_id=(detail or {}).get('artifact_id'),
                                                   data_version=str(row['due']))
        return self.runtime.fail_task_step(row['task_id'], key, attempt_id=attempt_id,
                                           failure_category=detail or 'report_failed',
                                           next_action='retry_after_review')

    def _record_unified_delivery(self, row, files, *, status, session_id=None):
        """将定时任务的本地产物和本地交付写入统一账本。

        这是持久化层的补充记录，不能改变 calendar_runs 的业务结果。账本写入失败
        会保留原有定时任务结果，并由下次查询暴露为未完成的统一交付记录。
        """
        if self.runtime is None or not files or not row['task_id']:
            return None
        if session_id is None:
            session = self.runtime.latest_session(row['task_id'])
            session_id = session['id'] if session else None
        if session_id is None:
            return None
        markdown = files.get('markdown')
        if not markdown:
            return None
        version = max(1, row['attempt'])
        artifact = next((item for item in self.runtime.artifacts(row['task_id'])
                         if item['kind'] == 'scheduled_report' and item['content_ref'] == markdown
                         and item['version'] == version), None)
        if artifact is None:
            artifact = self.runtime.record_artifact(
                row['task_id'], session_id, kind='scheduled_report', format='markdown',
                content_ref=markdown, version=version, status='ready')
        key = f"scheduled:{row['plan_id']}:{row['due']:.6f}:local"
        if version > 1:
            key += f':attempt:{version}'
        delivery = self.runtime.record_delivery(
            row['task_id'], artifact['id'], channel='local', target=markdown,
            idempotency_key=key, status='pending',
            request_digest=sha256(markdown.encode()).hexdigest(), retry_allowed=False)
        if delivery['status'] in {'pending', 'sending'}:
            self.runtime.finish_delivery(
                delivery['id'], 'sent', external_receipt=markdown,
                error_category=None, retry_allowed=False)
        return artifact

    def _task_report(self, row, spec, reply, pages):
        entry = self.catalog[spec['source']]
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
        labels = {
            'partial': '部分完成',
            'insufficient': '证据不足',
            'waiting': '等待基线或后续数据',
            'collection_failed': '采集失败',
            'failed': '执行失败',
            'empty': '无可交付内容',
        }
        status_note = f"\n\n状态：{labels[status]}" if status in labels else ''
        body = f'# {safe_title}\n\n计划时间 {stamp}（北京时间） · {entry.label}{status_note}\n\n{content}\n'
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
