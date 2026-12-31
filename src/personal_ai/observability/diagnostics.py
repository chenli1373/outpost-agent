from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import file_digest, sha256
import errno
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
import shutil
import sqlite3
import stat

from .storage import budget
from .trace_archive import archive_batch, verify_blocks
from ..persistence.repositories.history_index import cold_cache_batch
from ..file_lock import acquire_lock
from ..adapters.pi.runner import PI_AUTH_ERROR, PI_SETTINGS_ERROR, PI_THINKING_CHANGED, ROOT
from ..domain.calls import TRANSIENT_PROVIDER_ERRORS
from ..persistence.database import StateConflict
from ..persistence.database import Store, connection_settings, database_connection, database_problem
from ..persistence.migration import migration_contract
from ..persistence.repositories.runtime import RuntimeStore


DATABASE = 'tickets.sqlite3'
TABLES = ('tickets', 'memories', 'skill_versions', 'evaluations')
REASONS = {
    'Service stopped before completion': 'service_interrupted',
    'Service stopped before the evaluation finished': 'service_interrupted',
    'Authorization must be renewed after restore': 'authorization_required_after_restore',
    'Inbox authorization was withdrawn': 'authorization_withdrawn',
    '项目提炼与评测授权已变化': 'authorization_withdrawn',
    'Pinned context or Skill dependencies are no longer authorized': 'context_not_authorized',
    'Pinned memory is no longer active': 'memory_not_active',
    'Worker output failed schema validation': 'invalid_model_output',
    'Review: Worker output failed schema validation': 'invalid_review_output',
    'Re-review: Worker output failed schema validation': 'invalid_review_output',
    'Pi exceeded the per-call time limit': 'model_timeout',
    'Pi reached the model output limit without completing the artifact': 'model_output_limit',
    'Cannot start the local Pi adapter; check npm dependencies': 'pi_start_failed',
    'Configured Pi model context limits are unavailable': 'missing_model_limits',
    'Pi did not complete; check the configured provider and model': 'pi_did_not_complete',
    '模型协议状态错误，请重新建立会话并核对工具调用 ID': 'provider_protocol',
    PI_SETTINGS_ERROR: 'pi_settings',
    PI_AUTH_ERROR: 'provider_authentication',
    PI_THINKING_CHANGED: 'evaluation_thinking_level_changed',
    'Configured inbox or model changed since submission': 'evaluation_configuration_changed',
    'Evaluation versions changed since submission': 'evaluation_versions_changed',
    '项目已绑定 Skill，须按当前项目基线重新评估': 'evaluation_versions_changed',
    '项目当前基线与冻结版本不一致': 'evaluation_versions_changed',
    '冻结的 Skill 基线已变化': 'evaluation_versions_changed',
    'Evaluation context changed since submission; submit a new evaluation': 'evaluation_context_changed',
    '整包对照已有派发但结果未保存，须先核对，不能自动重放': 'evaluation_dispatch_response_unavailable',
    'Evaluation authorization or context changed during execution': 'evaluation_authorization_or_context_changed',
    'Candidate or baseline is no longer eligible for evaluation': 'evaluation_candidate_ineligible',
    'Evaluation material is no longer available': 'evaluation_material_unavailable',
    '评测案例与历史工单材料重复': 'evaluation_holdout_duplicate',
    '留出输入与历史回归文件快照重复': 'evaluation_holdout_duplicate',
    '留出案例的文件快照与历史回归材料重复': 'evaluation_holdout_duplicate',
    '留出案例使用了重复的文件快照': 'evaluation_holdout_duplicate',
    '评测案例与历史 Runtime 用户输入重复': 'evaluation_holdout_duplicate',
    '留出案例的后续输入与历史工单材料重复': 'evaluation_holdout_duplicate',
    '留出案例的后续输入与历史 Runtime 用户输入重复': 'evaluation_holdout_duplicate',
    '留出案例的文件快照与历史工单材料重复': 'evaluation_holdout_duplicate',
    '留出案例的文件快照与历史 Runtime 用户输入重复': 'evaluation_holdout_duplicate',
    '该批次的观察证据已删除': 'observation_evidence_changed',
    '冻结批次包含重复输入，请使用独立材料重新分批': 'observation_evidence_changed',
    '冻结的工单提炼证据已变化': 'observation_evidence_changed',
    '冻结的工单回归材料已变化': 'observation_evidence_changed',
    '候选预检工单已不属于当前项目的有效观察': 'observation_evidence_changed',
    '冻结的 Runtime 回归产物版本已变化': 'observation_evidence_changed',
    '冻结的 Runtime 提炼证据已变化': 'observation_evidence_changed',
    'Evaluation model did not complete': 'evaluation_model_did_not_complete',
    'Unexpected evaluation failure': 'unexpected_evaluation_failure',
    '自动模型调用额度已用完': 'daily_automatic_limit',
    'Cannot check the inbox': 'inbox_unavailable',
}


def private_directory(path):
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise StateConflict('Directory must be private and owned by the current user')


def regular(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise StateConflict('Expected a regular file, not a symlink or special file')


@contextmanager
def readonly_database(directory):
    path = directory / DATABASE
    regular(path)
    with database_connection(path, readonly=True) as db:
        yield db


def verify_database(db):
    if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok' or db.execute('PRAGMA foreign_key_check').fetchone():
        raise StateConflict('SQLite integrity check failed')
    counts = {table: db.execute(f'SELECT count(*) FROM {table}').fetchone()[0] for table in TABLES}
    if db.execute('''SELECT 1 FROM evaluations WHERE NOT json_valid(payload) OR NOT json_valid(scores)
                     UNION ALL SELECT 1 FROM skill_versions WHERE NOT json_valid(evidence) LIMIT 1''').fetchone():
        raise StateConflict('Stored evaluation or Skill metadata is invalid')
    return counts


def wiki_pages(directory):
    root = directory / 'wiki'
    if root.is_symlink():
        raise StateConflict('Wiki root must not be a symlink')
    for file in sorted(root.glob('*/*/*.md')):
        scope, slug, name = file.relative_to(root).parts
        if not (re.fullmatch(r'[0-9a-f]{16}', scope) and re.fullmatch(r'[a-z][a-z0-9-]{0,59}', slug)
                and re.fullmatch(r'[0-9]{8,}\.md', name)):
            continue
        if file.parent.is_symlink() or file.parent.parent.is_symlink():
            raise StateConflict('Wiki version directories must not be symlinks')
        regular(file)
        with file.open(encoding='utf-8') as stream:
            title, metadata, body = stream.read().split('\n', 2)
        page = json.loads(metadata.removeprefix('<!-- ').removesuffix(' -->'))
        if (not isinstance(page, dict) or not title.startswith('# ') or not body.strip()
                or page.get('slug') != slug or page.get('version') != int(file.stem)):
            raise StateConflict('Wiki version metadata is invalid')
        yield file


@contextmanager
def new_directory(source, destination):
    if destination.is_relative_to(source):
        raise StateConflict('Destination must be outside the source directory')
    destination.mkdir(mode=0o700)
    try:
        yield
    except BaseException:
        shutil.rmtree(destination)
        raise


def copy_state(source, destination):
    with readonly_database(source) as original, closing(sqlite3.connect(destination / DATABASE)) as copy:
        verify_database(original)
        # Inspect previews and take the SQLite snapshot from the same read transaction.
        original.execute('BEGIN')
        has_previews = original.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_edit_previews' "
                                         "AND type='table'").fetchone()
        if has_previews and original.execute('SELECT 1 FROM runtime_edit_previews LIMIT 1').fetchone():
            # Keep file bodies out of the archive and its disk journal.
            with closing(sqlite3.connect(':memory:')) as sanitized:
                sanitized.execute('PRAGMA temp_store=MEMORY')
                original.backup(sanitized)
                original.rollback()
                with sanitized:
                    sanitized.execute('DELETE FROM runtime_edit_snapshots')
                    sanitized.execute("UPDATE runtime_edit_previews SET preview=json_remove("
                                      "preview, '$.diff', '$.snapshot_artifact_id')")
                sanitized.execute('VACUUM')
                sanitized.backup(copy)
        else:
            original.backup(copy)
    # Follow the copied database's references, even when the live database is changing.
    with readonly_database(destination) as original:
        tables = {row[0] for row in original.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'skill_installations' in tables:
            from ..skills.library import read_installed_package

            for digest, in original.execute('SELECT DISTINCT digest FROM skill_installations'):
                package = read_installed_package(source, digest)
                for file in package.files:
                    target = destination / 'skill-resources' / digest / file.path
                    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    target.write_bytes(file.content)
                    target.chmod(0o400)
        if 'runtime_events' in tables:
            from ..runtime.skill_invocation import invocation_path

            for digest, in original.execute("""SELECT DISTINCT json_extract(detail, '$.digest')
                    FROM runtime_events WHERE type='skill_invocation_rendered'"""):
                file = invocation_path(source, digest)
                invocation_path(destination, digest, content=file.read_bytes())
    pages = 0
    for file in wiki_pages(source):
        target = destination / file.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(file, target)
        pages += 1
    return pages


_INCOMPLETE = '.outpost-incomplete'


def backup_files(directory):
    files = {}
    for path in directory.rglob('*'):
        if path.is_symlink():
            raise StateConflict('备份目录中存在链接，请核对文件来源。')
        if path.is_dir() or path.parent == directory and path.name in (
                _INCOMPLETE, DATABASE, DATABASE + '-wal', DATABASE + '-shm', DATABASE + '-journal'):
            continue
        regular(path)
        with path.open('rb') as stream:
            files[path.relative_to(directory).as_posix()] = file_digest(stream, 'sha256').hexdigest()
    return files


@contextmanager
def _backup_attempt(state, destination):
    try:
        with new_directory(state, destination):
            yield
    except (OSError, sqlite3.Error, ValueError) as error:
        if isinstance(error, FileExistsError):
            reason = 'exists'
        elif isinstance(error, PermissionError):
            reason = 'permission'
        elif getattr(error, 'errno', None) in (errno.ENOSPC, errno.EDQUOT) or database_problem(error) == 'full':
            reason = 'full'
        elif destination.is_relative_to(state):
            reason = 'inside_source'
        else:
            reason = 'unverified'
        # Only record a short code under the offline lock. Never create or repair a missing source.
        try:
            with readonly_database(state) as source:
                verify_database(source)
            with closing(sqlite3.connect((state / DATABASE).resolve().as_uri() + '?mode=rw', uri=True)) as db, db:
                db.execute("INSERT OR REPLACE INTO settings VALUES ('last_backup_failure',?)",
                           (json.dumps({'created_at': datetime.now(timezone.utc).isoformat(), 'reason': reason}),))
        except (sqlite3.Error, OSError, ValueError):
            pass
        raise


def write_snapshot(state, destination, *, publish=True):
    marker = destination / _INCOMPLETE
    marker.touch(exist_ok=False)
    pages = copy_state(state, destination)
    manifest = {'version': 1, 'files': backup_files(destination),
                'created_at': datetime.now(timezone.utc).isoformat()}
    with database_connection(destination / DATABASE) as db:
        db.execute("INSERT OR REPLACE INTO settings VALUES ('backup_manifest',?)", (json.dumps(manifest),))
        counts = verify_database(db)
        verify_blocks(db)
    size = sum(path.stat().st_size for path in destination.rglob('*') if path.is_file())
    if publish:
        marker.unlink()
    return pages, counts, {'created_at': manifest['created_at'], 'size_bytes': size}


def backup(state, destination):
    private_directory(state)
    lock = state / 'service.lock'
    regular(lock)
    with lock.open('rb') as stream:
        try:
            acquire_lock(stream, blocking=False)
        except BlockingIOError as error:
            raise StateConflict('Stop the service before making an offline backup') from error
        with _backup_attempt(state, destination):
            pages, counts, receipt = write_snapshot(state, destination)
        # 记录失败不能让已完成的备份丢失。无需保存外部目录名称或扫描其他磁盘。
        try:
            with database_connection(state / DATABASE) as db:
                db.execute("DELETE FROM settings WHERE key='last_backup_failure'")
                db.execute("INSERT OR REPLACE INTO settings VALUES ('last_backup',?)",
                           (json.dumps(receipt),))
        except (sqlite3.Error, OSError):
            return {'backup': str(destination), 'records': counts, 'wiki_versions': pages,
                    'warning': '备份已完成，但未能在原库记录备份时间。'}
    return {'backup': str(destination), 'records': counts, 'wiki_versions': pages}


def clear_runtime_history_index(state, *, observation_scope=None, project_digest=None,
                                reason='manual', before=None, dry_run=False):
    """Remove only derived Runtime history metadata while the service is stopped."""
    private_directory(state)
    lock = state / 'service.lock'
    regular(lock)
    with lock.open('rb') as stream:
        try:
            acquire_lock(stream, blocking=False)
        except BlockingIOError as error:
            raise StateConflict('Stop the service before clearing the Runtime history index') from error
        runtime = RuntimeStore(Store(state / DATABASE))
        return runtime.clear_history_index(observation_scope=observation_scope,
                                           project_digest=project_digest, reason=reason,
                                           before=before, dry_run=dry_run)


def _memory_changes(source, db):
    """Only trust the original state's own catalog, never paths supplied by a backup."""
    from .automatic_backup import _fingerprint
    from ..personalization.retirement import fact_signature

    if (source.parent.name != 'automatic-backups' or source.parent.is_symlink()
            or not re.fullmatch(r'\d{4}-\d\d-\d\d-[a-f0-9]{32}', source.name)):
        return None
    state = source.parent.parent
    private_directory(state)
    private_directory(source.parent)
    fingerprint = _fingerprint(source)
    disabled, deleted = [], []
    with readonly_database(state) as live:
        live.execute('BEGIN')
        entry = live.execute("SELECT value FROM settings WHERE key='automatic_snapshots'").fetchone()
        catalog = json.loads(entry[0]) if entry else {}
        if not isinstance(catalog, dict) or catalog.get(source.name) != fingerprint:
            return None
        for number, key, scope, status in db.execute(
                "SELECT id,key,scope,status FROM memories WHERE status!='deleted'"):
            current = live.execute('SELECT status FROM memories WHERE id=? AND key=? AND scope=?',
                                   (number, key, scope)).fetchone()
            if not current:
                audit = live.execute('''SELECT 1 FROM memory_deletion_audit
                    WHERE memory_id=? AND key_digest=? AND scope_digest=?''',
                    (number, sha256(key.encode()).hexdigest(), sha256(scope.encode()).hexdigest())).fetchone()
                if not audit:
                    raise StateConflict('原库记忆编号与备份不符，请检查备份来源。')
            if not current or current[0] == 'deleted':
                deleted.append((number,))
            elif status != 'disabled' and status != current[0]:
                disabled.append((number,))
        exclusions = []
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='main_learning_exclusions'").fetchone():
            restricted = {row[0] for row in live.execute('SELECT owner FROM main_learning_exclusions')}
            if restricted:
                exclusions = [(owner,) for owner, in db.execute('''SELECT id FROM main_conversation_sessions
                    EXCEPT SELECT owner FROM main_learning_exclusions''') if owner in restricted]
        # 原库可能已继续运行；只迁入否决，不携带恢复点之后的正文或授权。
        retired = list(live.execute('SELECT memory_id,signature,through,ticket_through FROM memory_source_exclusions'))
        # 仅有删除状态不能证明重建时仍会屏蔽原文。旧版缺少否决记录时按未核实处理。
        fingerprints = {number: signature for number, signature, _, _ in retired}
        removed = {number for number, in deleted}
        for number, text in db.execute("""SELECT id,value FROM memories WHERE scope='global'
                AND kind IN ('user','preference','feedback') AND status IN ('confirmed','disabled')"""):
            if number in removed and fingerprints.get(number) != fact_signature(text):
                return None
        lost = set()
        if db.execute('PRAGMA table_info(main_conversation_sessions)').fetchone():
            current_sessions = {row[0] for row in live.execute('SELECT id FROM main_conversation_sessions')}
            lost = {row[0] for row in db.execute('SELECT id FROM main_conversation_sessions')} - current_sessions
        stale_feedback = []
        if db.execute('PRAGMA table_info(feedback_evidence)').fetchone():
            for row in db.execute("SELECT note,scope,slot,setting FROM feedback_evidence WHERE kind='preference'"):
                if not live.execute("""SELECT 1 FROM feedback_evidence WHERE note=? AND scope=? AND slot=?
                        AND setting=? AND kind='preference'""", row).fetchone():
                    stale_feedback.append((row[0],))
    return disabled, deleted, exclusions, retired, stale_feedback, lost


def _reconcile_memories(source, db):
    from ..personalization.retirement import RestoreBoundary

    try:
        changes = _memory_changes(source, db)
    except (OSError, sqlite3.Error, StateConflict, TypeError, ValueError):
        changes = None
    messages = 0
    if db.execute('PRAGMA table_info(proactive_chat_state)').fetchone():
        if 'last_message_id' in {row[1] for row in db.execute('PRAGMA table_info(proactive_chat_state)')}:
            messages = db.execute('SELECT coalesce(max(last_message_id),0) FROM proactive_chat_state').fetchone()[0]
        else:
            messages = db.execute('SELECT coalesce(max(id),0) FROM main_conversation_messages').fetchone()[0]
    tickets = db.execute('SELECT coalesce(max(id),0) FROM tickets').fetchone()[0]
    works = {}
    if db.execute('PRAGMA table_info(main_work_items)').fetchone():
        works = dict(db.execute('SELECT number,origin FROM main_work_items'))
    if changes is None:
        memories = db.execute('SELECT coalesce(max(id),0) FROM memories').fetchone()[0]
        RestoreBoundary(messages, tickets, memories, works=tuple(works)).save(db)
        db.execute("UPDATE memories SET status='disabled' WHERE status IN ('confirmed','candidate')")
        # 只撤销派生学习依据，原始产物意见仍由用户查看。
        if db.execute('PRAGMA table_info(feedback_evidence)').fetchone():
            db.execute("DELETE FROM feedback_evidence WHERE kind='preference'")
        return {'checked': False}
    disabled, deleted, exclusions, retired, stale_feedback, lost = changes
    if lost:
        old = RestoreBoundary.load(db)
        sessions = dict(old.sessions)
        sessions.update(dict.fromkeys(lost, messages))
        hidden = set(old.works) | {number for number, origin in works.items() if origin in lost}
        RestoreBoundary(old.messages, old.tickets, old.memories, tuple(sessions.items()), tuple(sorted(hidden))).save(db)
    if stale_feedback:
        db.executemany('DELETE FROM feedback_evidence WHERE note=?', stale_feedback)
    db.executemany('''INSERT INTO memory_source_exclusions(memory_id,signature,through,ticket_through)
        VALUES (?,?,?,?) ON CONFLICT(memory_id) DO NOTHING''',
        ((number, signature, min(messages, through), min(tickets, ticket_through))
         for number, signature, through, ticket_through in retired))
    db.executemany("UPDATE memories SET status='disabled' WHERE id=?", disabled)
    db.executemany("UPDATE memories SET status='deleted',value='[已逻辑删除]' WHERE id=?", deleted)
    if exclusions:
        db.executemany('INSERT INTO main_learning_exclusions(owner) VALUES (?)', exclusions)
    return {'checked': True, 'disabled': len(disabled), 'deleted': len(deleted), 'restricted': len(exclusions),
            'isolated_sessions': len(lost)}


def _isolate_restored_work(db, tables, now):
    """备份是历史证据，不是恢复后继续执行、发送或访问目录的授权。"""
    for table in ('main_session_permission_modes', 'runtime_project_permission_mode',
                  'runtime_office_trust', 'runtime_project_trust', 'runtime_project_round_access',
                  'runtime_project_read_roots'):
        if table in tables:
            db.execute(f'DELETE FROM {table}')
    if 'runtime_input_queue' in tables:
        db.execute("UPDATE runtime_input_queue SET status='draft' WHERE status='queued'")
    if 'runtime_project_schedules' in tables:
        for task, remaining in db.execute('SELECT task_id,remaining FROM runtime_project_schedules WHERE remaining>0'):
            RuntimeStore._event(db, task, None, 'schedule_stopped',
                                {'reason': 'state_restored', 'remaining': remaining}, created_at=now)
        db.execute('UPDATE runtime_project_schedules SET remaining=0 WHERE remaining>0')
    if 'calendar_plans' in tables:
        db.execute("UPDATE calendar_plans SET state='paused' WHERE state='active'")
    if 'calendar_runs' in tables:
        columns = {r[1] for r in db.execute('PRAGMA table_info(calendar_runs)')}
        if 'notice' in columns:
            db.execute("UPDATE calendar_runs SET notice='unknown' WHERE notice='queued'")
        # 已入队的轮次独立于计划，不能在恢复后按到期时间自动补发。
        extra = ",stage='failed'" if 'stage' in columns else ''
        db.execute(f"""UPDATE calendar_runs SET status='failed',reason='authorization_required_after_restore',
            finished=?,delivery=CASE WHEN delivery!='pending' THEN delivery WHEN status='running' THEN 'unknown'
            ELSE 'not_delivered' END{extra} WHERE status IN ('pending','running')""",
            (datetime.fromisoformat(now).timestamp(),))
    if 'desktop_outbox' in tables:
        db.execute("""UPDATE desktop_outbox SET next_at=NULL,
            state=CASE WHEN state='sending' THEN 'unknown' ELSE 'suppressed' END WHERE next_at IS NOT NULL""")
    if 'runtime_delivery_attempts' in tables:
        db.execute("""UPDATE runtime_delivery_attempts SET status='unknown',retry_allowed=0,finished_at=?
            WHERE status='sending'""", (now,))
    if 'runtime_tool_calls' in tables:
        calls = db.execute("""UPDATE runtime_tool_calls SET finished_at=?,reason='state_restored',
            status=CASE WHEN status='proposed' OR side_effect='none' THEN 'cancelled' ELSE 'unknown' END
            WHERE status IN ('proposed','dispatched') RETURNING task_id,session_id,id,status""", (now,))
        for task, session, record, status in calls:
            RuntimeStore._event(db, task, session, 'tool_interrupted', {'id': record, 'status': status}, created_at=now)
    if {'runtime_tasks', 'runtime_sessions', 'runtime_attempts', 'runtime_events'} <= tables:
        # 恢复扫描会接管 running 和 paused；同步关闭当前尝试，不触碰历史尝试。
        for task, in db.execute("SELECT id FROM runtime_tasks WHERE status IN ('running','paused')").fetchall():
            session = db.execute("""SELECT id FROM runtime_sessions WHERE task_id=? AND role='executor'
                ORDER BY attempt DESC,id DESC LIMIT 1""", (task,)).fetchone()
            unknown = 'runtime_tool_calls' in tables and db.execute("""SELECT 1 FROM runtime_tool_calls
                WHERE task_id=? AND status='unknown' AND resolution IS NULL LIMIT 1""", (task,)).fetchone()
            status, reason = ('awaiting_user', 'tool_result_missing') if unknown else (
                'interrupted', 'authorization_required_after_restore')
            db.execute('UPDATE runtime_tasks SET status=?,updated_at=? WHERE id=?', (status, now, task))
            db.execute("""UPDATE runtime_sessions SET status=?,updated_at=? WHERE task_id=?
                AND status IN ('running','paused')""", (status, now, task))
            db.execute("""UPDATE runtime_attempts SET status=?,reason=?,updated_at=? WHERE task_id=?
                AND status IN ('running','paused')""", (status, reason, now, task))
            RuntimeStore._event(db, task, session[0] if session else None, 'session_finished',
                                {'status': status, 'reason': reason}, created_at=now)


def restore(source, destination):
    private_directory(source)
    if (source / _INCOMPLETE).exists() or (source / _INCOMPLETE).is_symlink():
        raise StateConflict('这份备份尚未完成，请等备份结束或选择其他完整备份。')
    lock = source / 'service.lock'
    if lock.exists() or lock.is_symlink():
        raise StateConflict('Restore requires a backup directory, not a service state directory')
    with new_directory(source, destination):
        pages = copy_state(source, destination)
        with closing(sqlite3.connect(destination / DATABASE)) as db, db:
            from ..persistence.memory_schema import initialize_memory_schema
            db.execute('PRAGMA foreign_keys=ON')
            db.row_factory = sqlite3.Row
            initialize_memory_schema(db)
            db.row_factory = None
            saved = db.execute("SELECT value FROM settings WHERE key='backup_manifest'").fetchone()
            if saved:
                manifest = json.loads(saved[0])
                if (not isinstance(manifest, dict) or manifest.get('version') != 1
                        or manifest.get('files') != backup_files(destination)):
                    raise StateConflict('备份文件缺失或内容已变化，已停止恢复。请保留原件，换一份完整备份。')
                db.execute("DELETE FROM settings WHERE key='backup_manifest'")
            db.execute("DELETE FROM settings WHERE key IN ('last_backup','last_backup_failure','automatic_backup','automatic_snapshots','personal_memory_check')")
            review = _reconcile_memories(source, db)
            db.execute("INSERT OR REPLACE INTO settings VALUES ('last_restore',?)",
                       (json.dumps({'memory_review': review, 'created_at': manifest.get('created_at') if saved else None,
                                    'checked_at': datetime.now(timezone.utc).isoformat()}),))
            db.execute('UPDATE inbox_policies SET model=NULL,paused=1,epoch=epoch+1')
            db.execute("DELETE FROM settings WHERE key IN ('auto_source','auto_model','memory_sharing',"
                       "'companion_preference_grant','chat_grant_revision','memory_sweep') "
                       "OR key GLOB 'memory_sharing:*'")
            reason = 'Authorization must be renewed after restore'
            if 'review_resume' in {row[1] for row in db.execute('PRAGMA table_info(tickets)')}:
                pending = db.execute("""UPDATE tickets SET status='failed',auto_queued=0,review_resume=NULL,error=?
                                        WHERE status='queued' AND review_resume IS NOT NULL RETURNING id""",
                                     (reason,)).fetchall()
                db.executemany("INSERT INTO events(ticket_id,status,detail) VALUES (?,'failed',?)",
                               [(ticket_id, reason) for (ticket_id,) in pending])
                db.execute('UPDATE tickets SET review_resume=NULL WHERE review_resume IS NOT NULL')
            for before, after in [('queued', 'observed'), ('running', 'interrupted')]:
                changed = db.execute('''UPDATE tickets SET status=?,auto_queued=0,error=? WHERE status=? RETURNING id''',
                                     (after, reason, before)).fetchall()
                db.executemany('INSERT INTO events(ticket_id,status,detail) VALUES (?,?,?)',
                               [(ticket_id, after, reason) for (ticket_id,) in changed])
            db.execute('''UPDATE evaluations SET status=CASE WHEN status='queued' THEN 'not_run' ELSE 'interrupted' END,
                          error=? WHERE status IN ('queued','running','cancelling')''', (reason,))
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            now = datetime.now(timezone.utc).isoformat()
            if 'model_authorized' in {row[1] for row in db.execute('PRAGMA table_info(discovery_suggestions)')}:
                db.execute('UPDATE discovery_suggestions SET model_authorized=0 WHERE model_authorized=1')
                if {'runtime_tasks', 'runtime_events'} <= tables:
                    db.execute("""INSERT INTO runtime_events(task_id,type,detail,created_at)
                                  SELECT t.id,'discovery_recovery_required',?,? FROM runtime_tasks t
                                  JOIN discovery_suggestions d ON d.task_id=t.id WHERE t.status='running'
                                  AND NOT EXISTS (SELECT 1 FROM runtime_events e WHERE e.task_id=t.id
                                                  AND e.type IN ('task_started','discovery_recovery_required'))""",
                               (json.dumps({'reason': 'state_restored'}), now))
            # 恢复副本不能继承空闲整理授权，原话和禁止学习的设置保留。
            if 'wechat_private_binding' in tables:
                # 旧绑定可能在备份后被撤回。新绑定会分配新的 generation，旧投递不再生效。
                columns = {row[1] for row in db.execute('PRAGMA table_info(wechat_private_binding)')}
                reset = ['active=0']
                reset.extend(f'{name}=NULL' for name in ('main_session_id', 'memory_mode', 'memory_identity',
                                                         'memory_epoch') if name in columns)
                db.execute('UPDATE wechat_private_binding SET ' + ','.join(reset))
                if 'runtime_input_queue' in tables:
                    db.execute("DELETE FROM runtime_input_queue WHERE source='external' AND request_id GLOB 'wechat:[0-9]*'")
            if 'conversation_pending_context' in tables:
                # 旧副本中的确认请求不是恢复后的授权，原提案和审计记录保留。
                db.execute("""UPDATE conversation_pending_context SET status='expired',expires_at=CURRENT_TIMESTAMP
                              WHERE status='active' AND kind='approval'""")
            if 'main_dream_policy' in tables:
                db.execute('DELETE FROM main_dream_policy')
            if 'main_dream_versions' in tables:
                db.execute('DELETE FROM main_dream_versions')
            if 'main_dream_queue' in tables:
                db.execute("UPDATE main_dream_queue SET status='uncertain' WHERE status='running'")
                db.execute("DELETE FROM main_dream_queue WHERE status!='uncertain'")
                if 'progress' in {row[1] for row in db.execute('PRAGMA table_info(main_dream_queue)')}:
                    db.execute("UPDATE main_dream_queue SET progress='{}'")
            if 'proactive_chat_state' in tables:
                db.execute('UPDATE proactive_chat_state SET enabled=0,next_due_at=NULL WHERE id=1')
            if 'skill_observation_trials' in tables and 'status' in {row[1] for row in db.execute(
                    'PRAGMA table_info(skill_observation_trials)')}:
                db.execute("""UPDATE skill_observation_trials SET status='interrupted',
                              diagnostic='authorization_required_after_restore' WHERE status IN ('queued','running')""")
            if 'skill_observation_policies' in tables:
                db.execute('UPDATE skill_observation_policies SET extract_enabled=0,publish_enabled=0')
            if 'installed_skill_revision_policies' in tables:
                db.execute('UPDATE installed_skill_revision_policies SET enabled=0,revision=revision+1 WHERE enabled=1')
            if 'skill_package_revision_controls' in tables:
                db.execute('''UPDATE skill_package_revision_controls SET authorized=0,epoch=epoch+1,
                    state=CASE WHEN state IN ('queued','running') THEN 'waiting' ELSE state END,
                    error='authorization_required_after_restore' WHERE authorized=1''')
            if 'skill_auto_revisions' in tables:
                db.execute("""UPDATE settings SET value=json_set(value, '$.enabled', json('false'),
                              '$.epoch', json_extract(value, '$.epoch') + 1)
                              WHERE key GLOB 'skill_auto_revision:*' AND json_extract(value, '$.enabled')=1""")
                db.execute("""UPDATE skill_auto_revisions SET status='waiting',
                              diagnostic='authorization_required_after_restore'
                              WHERE status IN ('queued','running')""")
            if 'repair_runs' in tables:
                Store.interrupt_repairs(db, 'authorization_required_after_restore')
            if 'model_calls' in tables:
                db.execute("UPDATE model_calls SET stop_reason='interrupted' WHERE stop_reason='pending'")
            columns = {row[1] for row in db.execute('PRAGMA table_info(runtime_permissions)')}
            if columns:
                expiry = ',expires_at=NULL' if 'expires_at' in columns else ''
                file_scope = ',read_files=NULL' if 'read_files' in columns else ''
                write_scope = ',write_roots=NULL' if 'write_roots' in columns else ''
                revoked = db.execute(f'''UPDATE runtime_permissions
                                          SET state='revoked',capabilities='[]',updated_at=?{expiry}{file_scope}{write_scope}
                                          WHERE state='authorized' RETURNING task_id''', (now,)).fetchall()
                db.executemany('''INSERT INTO runtime_events(task_id,type,detail,created_at)
                                  VALUES (?,'permission_revoked',?,?)''',
                               [(task_id, json.dumps({'reason': 'state_restored'}), now) for task_id, in revoked])
            if {'runtime_model_calls', 'runtime_events'} <= tables:
                sessions = db.execute("""SELECT DISTINCT task_id,session_id FROM runtime_model_calls
                                         WHERE status='started'""").fetchall()
                for task_id, session_id in sessions:
                    RuntimeStore.reconcile_interrupted_model_calls(db, task_id, session_id)
            _isolate_restored_work(db, tables, now)
        with readonly_database(destination) as db:
            counts = verify_database(db)
            verify_blocks(db)
        (destination / 'service.lock').touch(mode=0o600, exist_ok=False)
    isolation = review.get('isolated_sessions', 0)
    notice = f'已隔离原库已不存在的 {isolation} 个会话的旧消息和工作标题。' if isolation else ''
    return {'restored': str(destination), 'records': counts, 'wiki_versions': pages,
            'automatic_intake': 'off', 'model_sharing': 'off', 'dreaming': 'off',
            'file_check': '关联文件校验通过' if saved else '旧备份没有文件清单，无法核对原始文件是否齐全',
            'memory_review': review,
            'memory_notice': ('已按原库核对记忆状态和禁止学习的会话。' + notice if review['checked'] else
                              '无法核对备份后的变更，已停用旧记忆并隔离旧对话的自动引用。') +
                             '原始对话仍保留。记忆共享与空闲整理已关闭，自动摘要需重新生成。'
                             '恢复副本需重新授权，定时计划已暂停，未发通知不会补发。不会沿用原微信绑定。如需微信，请重新连接并选择共享范围。'
                             '请先查看个人记忆，再按需说“开启记忆共享”或“开启空闲整理”。'}


def reason_code(error):
    if error in REASONS:
        return REASONS[error]
    if error and re.fullmatch(r'(Execution|Review|Revision|Re-review|Model request): context limit exceeded.*', error):
        return 'context_limit'
    if error and error.startswith('dispatch_budget_exhausted（'):
        return 'dispatch_budget_exhausted'
    if error and error.startswith('daily_dispatch_budget_exhausted（'):
        return 'daily_dispatch_budget_exhausted'
    if error == '双侧独立审查均未通过，已停止后续对照':
        return 'independent_review_failed'
    if error == '候选历史案例预检未通过':
        return 'candidate_preflight_failed'
    if error and error.startswith('Daily automatic model call limit reached;'):
        return 'daily_automatic_limit'
    return 'unclassified' if error else None


def evaluation_diagnostic(db, evaluation_id, status, error):
    diagnostic = {'reason': 'evaluation_cancelled' if status == 'cancelled' else reason_code(error)}
    if diagnostic['reason'] == 'invalid_review_output':
        diagnostic['failure_stage'] = error.partition(':')[0]
    columns = {column['name'] for column in db.execute('PRAGMA table_info(model_calls)')}
    if columns:
        diagnostic['last_dispatched_case'] = db.execute('''SELECT MAX(attempt) FROM model_calls
            WHERE kind='evaluation' AND owner=?''', (evaluation_id,)).fetchone()[0]
    if status == 'failed' and {'stage', 'stop_reason'} <= columns:
        diagnostic['failed_dispatches'] = [dict(call) for call in db.execute('''
            SELECT DISTINCT attempt AS "case",stage,stop_reason FROM model_calls
            WHERE kind='evaluation' AND owner=? AND stop_reason NOT IN ('completed','pending')
            ORDER BY attempt,stage,stop_reason''', (evaluation_id,))]
        reasons = {call['stop_reason'] for call in diagnostic['failed_dispatches']}
        if diagnostic['reason'] == 'unclassified' and len(reasons) == 1:
            reason, = reasons
            if reason.startswith(('provider_', 'replay_')) or reason in {'timeout', 'output_limit'}:
                diagnostic['reason'] = reason
        elif (diagnostic['reason'] == 'unclassified' and len(reasons) > 1
              and reasons <= TRANSIENT_PROVIDER_ERRORS | {'timeout'}):
            diagnostic['reason'] = 'evaluation_transient_failure'
        if 'replay_tool_failed' in reasons:
            detail = re.fullmatch(r'文件回放工具 ([a-zA-Z0-9_:-]{1,80}) 未成功（([a-z][a-z0-9_]{0,79})）', error or '')
            if detail is not None:
                tool, reason = detail.groups()
                diagnostic['replay_tool_failure'] = {'tool': tool, 'reason': reason}
    return diagnostic



def package_output_diagnostic(db, revision, *, context_budget=None):
    """最近一次修订派发的已保存用量及本地 Pi 预算。"""
    call = db.execute("""SELECT id,stage,stop_reason,tokens_partial,token_usage FROM model_calls
        WHERE kind='skill_package_revision' AND owner=? ORDER BY id DESC LIMIT 1""", (revision,)).fetchone()
    if call is None or call['stop_reason'] != 'output_limit':
        return None
    usage = json.loads(call['token_usage']) if call['token_usage'] is not None else {}
    output, reasoning = usage.get('output'), usage.get('reasoning')
    complete = (not call['tokens_partial'] and output is not None and reasoning is not None
                and not {'output', 'reasoning'}.intersection(usage.get('partial_fields', [])))
    all_reasoning = bool(complete and output > 0 and reasoning == output)
    frozen_budget = None
    if context_budget is not None:
        window, reserve, thinking = context_budget
        frozen_budget = {'context_window': window, 'output_reserve': reserve, 'thinking_level': thinking}
    return {'reason': 'output_limit', 'call_id': call['id'], 'stage': call['stage'],
            'frozen_pi_budget': frozen_budget,
            'reported_output_tokens': output, 'reported_reasoning_tokens': reasoning,
            'usage_complete': complete, 'reported_output_all_reasoning': all_reasoning if complete else None,
            'summary': ('供应商报告本次输出额度全部用于推理，当前阶段未完成。' if all_reasoning else
                        '模型达到输出上限，当前阶段未完成；不能据此判断全部额度用于推理。'),
            'next_action': '先核对冻结模型的输出上限、推理能力声明和实际请求参数。'
                           'Pi 内的思考档位与供应商收到的请求字段需分别核对。追加派发次数不会提高单次输出额度。'
                           '更改模型配置会改变冻结身份，不能在原请求中静默切换。'}


PI_PROTOCOLS = {'openai-completions', 'openai-responses', 'anthropic-messages'}


def model_configuration_diagnostic(value):
    """Inspect the local Pi catalog without contacting a provider or revealing secrets."""
    providers = value.get('providers') if isinstance(value, dict) else None
    if not isinstance(providers, dict) or not providers:
        return {'status': 'invalid', 'providers': []}

    details = []
    for name, definition in providers.items():
        item = {'name': str(name), 'status': 'ready'}
        if not isinstance(definition, dict):
            item['status'] = 'invalid_provider'
            details.append(item)
            continue

        protocol = definition.get('api')
        item['protocol'] = protocol if isinstance(protocol, str) else None
        item['protocol_status'] = ('supported' if protocol in PI_PROTOCOLS else 'unsupported')
        base_url = definition.get('baseUrl')
        parsed = urlsplit(base_url) if isinstance(base_url, str) else None
        if not parsed or parsed.scheme not in {'http', 'https'} or not parsed.hostname:
            item['status'] = 'invalid_base_url'
        elif item['protocol_status'] == 'unsupported':
            item['status'] = 'unsupported_protocol'

        credential = definition.get('apiKey')
        if isinstance(credential, str) and credential.startswith('$') and len(credential) > 1:
            credential_env = credential[1:]
            item['credential_env'] = credential_env
            item['credential'] = 'configured' if os.getenv(credential_env) else 'missing'
            if item['credential'] == 'missing' and item['status'] == 'ready':
                item['status'] = 'missing_credential'
        elif isinstance(credential, str) and credential:
            item['credential'] = 'inline'
        else:
            item['credential'] = 'missing'
            if item['status'] == 'ready':
                item['status'] = 'missing_credential'

        models = definition.get('models')
        valid_models = (isinstance(models, list) and bool(models)
                        and all(isinstance(model, dict) and isinstance(model.get('id'), str)
                                and bool(model['id'].strip()) for model in models))
        item['model_count'] = len(models) if isinstance(models, list) else 0
        if not valid_models and item['status'] == 'ready':
            item['status'] = 'invalid_models'
        details.append(item)

    statuses = {item['status'] for item in details}
    if any(status.startswith('invalid') or status == 'unsupported_protocol' for status in statuses):
        status = 'invalid'
    elif 'missing_credential' in statuses:
        status = 'missing_credentials'
    else:
        status = 'ready'
    return {'status': status, 'providers': details}


def model_configuration_paths(state):
    direct = state / 'pi/models.json'
    paths = [direct] if direct.exists() or direct.is_symlink() else []
    generated = state / 'configured-models'
    if generated.is_symlink() or not generated.is_dir():
        return paths
    try:
        children = sorted(generated.iterdir(), key=lambda path: path.name)
    except OSError:
        return []
    for child in children:
        if child.is_symlink() or not child.is_dir():
            continue
        candidate = child / 'models.json'
        if candidate.exists() or candidate.is_symlink():
            paths.append(candidate)
    return paths


def _directory_size(state, *parts, limit=20000):
    """Count local regular files only. Unknown is preferable to a partial total."""
    seen = set()
    total = 0

    def scan(directory, remaining):
        nonlocal total, limit
        if not remaining:
            raise OSError('directory nesting limit')
        with os.scandir(directory) as entries:
            for entry in entries:
                limit -= 1
                if limit < 0:
                    raise OSError('directory entry limit')
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    scan(entry.path, remaining - 1)
                elif stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) not in seen:
                    seen.add((info.st_dev, info.st_ino))
                    total += info.st_size

    try:
        directory = state
        for part in parts:
            directory = directory / part
            try:
                if not stat.S_ISDIR(directory.lstat().st_mode):
                    return None
            except FileNotFoundError:
                return 0
        scan(directory, 48)
    except OSError:
        return None
    return total


def _storage_breakdown(state, db, report, archive_root, growth):
    page = db.execute('PRAGMA page_size').fetchone()[0]
    reusable = page * db.execute('PRAGMA freelist_count').fetchone()[0]
    size = report['size_bytes']
    details = dict(reusable_bytes=reusable, used_page_bytes=max(0, size - reusable),
                   cache_preview_count=cold_cache_batch(db),
                   trace_preview_count=archive_batch(db)[1],
                   workspace_bytes=_directory_size(state, 'runtime-workspace'),
                   output_bytes=_directory_size(Path(archive_root).parent, Path(archive_root).name)
                   if archive_root else _directory_size(state, 'outputs'),
                   log_bytes=_directory_size(state, 'logs'))
    if 'free_bytes' in report:
        details.update(budget(size, report['free_bytes'], growth))
    try:
        upgrades = journals = 0
        with os.scandir(state) as entries:
            for entry in entries:
                if not entry.is_file(follow_symlinks=False):
                    continue
                if entry.name.startswith('before-dispatch-') and entry.name.endswith('.sqlite3'):
                    upgrades += entry.stat(follow_symlinks=False).st_size
                elif entry.name in (DATABASE + '-wal', DATABASE + '-shm', DATABASE + '-journal'):
                    journals += entry.stat(follow_symlinks=False).st_size
        details.update(upgrade_backup_bytes=upgrades, journal_bytes=journals)
    except OSError:
        details.update(upgrade_backup_bytes=None, journal_bytes=None)
    try:
        index_bytes, trace_bytes, snapshot_bytes = db.execute("""SELECT
            coalesce(sum(pgsize) FILTER (WHERE name='runtime_history_index' OR name IN
                (SELECT name FROM sqlite_schema WHERE type='index')),0),
            coalesce(sum(pgsize) FILTER (WHERE name GLOB 'trace_*'),0),
            coalesce(sum(pgsize) FILTER (WHERE name GLOB 'runtime_*snapshots'),0)
            FROM dbstat WHERE aggregate=1""").fetchone()
    except sqlite3.Error:
        index_bytes = trace_bytes = snapshot_bytes = None
    details.update(trace_bytes=trace_bytes, snapshot_bytes=snapshot_bytes)
    enabled = db.execute("SELECT 1 FROM settings WHERE key='automatic_backup' AND value='on'").fetchone()
    return {**details, 'automatic': bool(enabled), 'automatic_bytes': _directory_size(state, 'automatic-backups'),
            'index_bytes': index_bytes, 'wechat_image_bytes': _directory_size(state, 'wechat', 'images'),
            'script_cache_bytes': _directory_size(state, 'script-environments'),
            'wiki_bytes': _directory_size(state, 'wiki')}


def doctor(state: Path, *, ticket=None, evaluation=None, migration=False, storage=False, archive_root=None, growth=0):
    result = {'confirmed': {}, 'limitations': [
        '持有锁不能证明 HTTP 服务正在响应。',
        'Pi 静态检查不能验证凭据、网络连通性或模型调用是否成功。',
    ]}
    checks = result['confirmed']
    try:
        private_directory(state)
        checks['state'] = 'private'
    except (OSError, StateConflict):
        checks['state'] = 'missing_or_not_private'
        return result

    lock = state / 'service.lock'
    try:
        regular(lock)
        with lock.open('rb') as stream:
            try:
                acquire_lock(stream, shared=True, blocking=False)
                checks['service_lock'] = 'free'
            except BlockingIOError:
                checks['service_lock'] = 'held'
    except (OSError, StateConflict):
        checks['service_lock'] = 'unavailable'

    pi = {'adapter_present': (ROOT / 'src/pi/adapter.mts').is_file(),
          'node_executable': os.access(ROOT / 'node_modules/.bin/node', os.X_OK),
          'rpc_package_present': (ROOT / 'node_modules/@earendil-works/pi-coding-agent/package.json').is_file()}
    configurations = []
    for config in model_configuration_paths(state):
        relative = str(config.relative_to(state))
        item = {'path': relative}
        try:
            regular(config)
            with config.open(encoding='utf-8') as stream:
                value = json.load(stream)
            item['status'] = ('readable' if isinstance(value, dict)
                              and isinstance(value.get('providers', {}), dict) else 'invalid')
            if item['status'] == 'readable':
                item['diagnostic'] = model_configuration_diagnostic(value)
        except (OSError, ValueError, StateConflict):
            item['status'] = 'invalid_or_unreadable'
        configurations.append(item)

    if not configurations:
        pi['custom_models'] = 'not_configured'
    elif all(item['status'] == 'readable' for item in configurations):
        pi['custom_models'] = 'readable'
    else:
        pi['custom_models'] = 'invalid_or_unreadable'
    pi['model_configurations'] = configurations
    if len(configurations) == 1 and configurations[0]['status'] == 'readable':
        pi['model_configuration'] = configurations[0]['diagnostic']
    checks['pi'] = pi

    try:
        with readonly_database(state) as db:
            if migration:
                db.execute('BEGIN')
            checks['database'] = {'status': 'readable', 'records': verify_database(db),
                                  'diagnostic_connection': connection_settings(db),
                                  'size_bytes': db.execute('PRAGMA page_count').fetchone()[0] *
                                                db.execute('PRAGMA page_size').fetchone()[0]}
            try:
                checks['database']['free_bytes'] = shutil.disk_usage(state).free
            except OSError:
                pass
            for key, raw in db.execute("SELECT key,value FROM settings WHERE key IN "
                                       "('last_backup','last_restore','last_backup_failure')"):
                try:
                    value = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if isinstance(value, dict):
                    names = ('created_at', 'reason') if key == 'last_backup_failure' else ('created_at', 'checked_at', 'size_bytes')
                    checks['database'][key] = {name: value.get(name) for name in names}
                    if key == 'last_restore' and isinstance(value.get('memory_review'), dict):
                        checks['database'][key]['memory_review'] = value['memory_review']
            if storage:
                checks['database']['storage'] = _storage_breakdown(state, db, checks['database'], archive_root, growth)
            if migration:
                checks['database']['migration'] = migration_contract(db)
            if ticket is not None:
                row = db.execute('''SELECT status,attempts,error,draft IS NOT NULL AS has_draft,
                                 revision IS NOT NULL AS has_revision,review IS NOT NULL AS has_review
                                 FROM tickets WHERE id=?''', (ticket,)).fetchone()
                if row:
                    stage = ('final_review_saved' if row['has_review'] and row['status'] == 'ready'
                             else 'revision_saved' if row['has_revision'] else 'initial_review_saved' if row['has_review']
                             else 'draft_saved' if row['has_draft'] else None)
                    checks['ticket'] = {'id': ticket, 'status': row['status'], 'attempts': row['attempts'],
                                        'last_saved_stage': stage, 'reason': reason_code(row['error'])}
                    if any(column['name'] == 'stage' for column in db.execute('PRAGMA table_info(model_calls)')):
                        call = db.execute('''SELECT stage,stop_reason FROM model_calls
                            WHERE kind='ticket' AND owner=? AND attempt=? ORDER BY id DESC LIMIT 1''',
                            (ticket, row['attempts'])).fetchone()
                        checks['ticket']['last_dispatch'] = dict(call) if call else None
                else:
                    checks['ticket'] = {'id': ticket, 'status': 'not_found'}
            if evaluation is not None:
                row = db.execute('SELECT status,progress,error FROM evaluations WHERE id=?', (evaluation,)).fetchone()
                if row:
                    checks['evaluation'] = {'id': evaluation, 'status': row['status'], 'completed_cases': row['progress'],
                                            **evaluation_diagnostic(db, evaluation, row['status'], row['error'])}
                else:
                    checks['evaluation'] = {'id': evaluation, 'status': 'not_found'}
    except (OSError, sqlite3.Error, StateConflict) as error:
        checks['database'] = {'status': database_problem(error)}
    return result
