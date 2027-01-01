"""同一 SQLite 快照中的总会话任务索引。客户端只保存校验值，不改写业务状态。"""
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path

from ...domain.questions import QUESTION_BLOCKERS
from ...domain.delivery import DeliveryCheck
from . import deliveries, work_notices, work_proactivity, work_sync
from .session_inputs import SessionInputs
from .usage_view import task_usage
from .work_presentation import WORK_TITLE_SQL, editable_status, question_view


def _index(db, owner, *, statuses=(), query=None, before_updated_at=None, before_task_id=None, limit=4096,
           task_ids=None):
    # 工作台是用户级的成果视图，而不是当前会话的消息附件列表。只从仍然可见的
    # Main 会话回执建立索引；Companion、工作线程、归档/删除会话不能把成果带入这里。
    conditions = ['t.session_deleted_at IS NULL', 'NOT t.session_archived']
    params = []
    if task_ids is not None:
        conditions.append('t.id IN (SELECT value FROM json_each(?))')
        params.append(json.dumps(task_ids))
    if statuses:
        placeholders = ','.join('?' for _ in statuses)
        conditions.append(f't.status IN ({placeholders})')
        params.extend(statuses)
    if query and query.strip():
        # 不允许通过搜索命中与否推断已撤权任务的标题、摘要或目录。
        conditions.append("(g.state='declared' OR (g.state='authorized' AND julianday(g.expires_at)>julianday('now')))")
        needle = query.strip().lower()
        # 标题是统一展示 SQL，项目名和摘要也必须进入搜索；搜索只过滤卡片，
        # 不会把任何匹配文本注入当前会话。
        conditions.append(f"instr(lower(coalesce(({WORK_TITLE_SQL}), '') || ' ' || coalesce(json_extract(o.proposal,'$.goal_summary'), '') || ' ' || coalesce(p.directory, '')), ?) > 0")
        params.append(needle)
    if before_updated_at is not None:
        if before_task_id is None:
            raise ValueError('before_task_id is required with before_updated_at')
        conditions.append('(t.updated_at,t.id) < (?,?)')
        params.extend((before_updated_at, before_task_id))
    where = ' AND '.join(conditions)
    limit = max(1, min(int(limit), 4096))
    params.append(limit + 1)
    rows = db.execute(f'''WITH eligible_sessions AS (
        SELECT s.id FROM main_conversation_sessions s
        WHERE s.archived=0 AND s.work_thread=0
          AND NOT EXISTS (SELECT 1 FROM proactive_chat_sessions p WHERE p.session_id=s.id)
          AND NOT EXISTS (SELECT 1 FROM main_learning_exclusions x WHERE x.owner=s.id)
    )
        SELECT t.id,v.sequence,t.status,t.created_at,t.updated_at,t.applied_revision,t.result_revision,t.input_revision,
            {SessionInputs.DESIRED_SQL} AS desired_revision,t.execution_priority,t.work_display,
            owned.id AS latest_receipt,dispatch.first_receipt,dispatch.origin,
            (SELECT x.notice||':'||x.state||':'||coalesce(x.reply,'') FROM work_notice_state n JOIN work_presentations x ON x.notice=n.message
             WHERE n.task=t.id AND n.receipt=owned.id AND n.outcome=(
                SELECT max(e.id) FROM runtime_events e WHERE e.task_id=t.id AND e.type IN
                ('session_finished','session_started','user_message','material_scope_reset'))) AS presentation,
            coalesce(dispatch.owner,owned.session_id) AS source_session, p.directory,
            {WORK_TITLE_SQL} AS title,
            json_extract(o.proposal,'$.goal_summary') AS summary,
            (SELECT max(id) FROM runtime_events WHERE task_id=t.id) AS event_id,
            (SELECT max(updated_at) FROM runtime_task_steps WHERE task_id=t.id) AS step_at,
            (SELECT max(id) FROM runtime_tool_calls WHERE task_id=t.id) AS last_tool,
            (SELECT max(finished_at) FROM runtime_tool_calls WHERE task_id=t.id) AS tool_at,
            (SELECT max(id) FROM runtime_model_calls WHERE task_id=t.id) AS last_call,
            (SELECT max(finished_at) FROM runtime_model_calls WHERE task_id=t.id) AS call_at,
            (SELECT max(id) FROM runtime_artifacts WHERE task_id=t.id) AS artifact_watermark,
            (SELECT max(coalesce(finished_at,started_at)) FROM runtime_delivery_attempts WHERE task_id=t.id) AS delivery_at,
            (SELECT max(id) FROM runtime_attempts WHERE task_id=t.id) AS attempt_id,
            (SELECT reason FROM runtime_attempts WHERE task_id=t.id ORDER BY id DESC LIMIT 1) AS block_reason,
            g.updated_at AS grant_at,CASE WHEN g.state='authorized' AND
                coalesce(julianday(g.expires_at),0)<=julianday('now') THEN 'expired' ELSE g.state END AS permission_state
        FROM runtime_tasks t
        JOIN main_conversation_messages owned ON owned.id=(
            SELECT l.receipt FROM main_work_tasks l JOIN main_conversation_messages m ON m.id=l.receipt
            JOIN eligible_sessions s ON s.id=m.session_id
            WHERE l.task=t.id AND m.role='assistant' ORDER BY l.receipt DESC LIMIT 1)
        LEFT JOIN work_sync_tasks v ON v.task=t.id
        LEFT JOIN runtime_permissions g ON g.task_id=t.id
        LEFT JOIN runtime_project_sessions p ON p.task_id=t.id
        LEFT JOIN work_dispatch_sequences dispatch ON dispatch.task=t.id AND dispatch.owner=(
            SELECT d.owner FROM work_dispatch_sequences d JOIN eligible_sessions s ON s.id=d.owner
            WHERE d.task=t.id ORDER BY d.first_receipt,d.owner LIMIT 1)
        LEFT JOIN work_dispatch_operations o ON o.receipt=dispatch.first_receipt AND o.status='accepted'
            AND json_valid(o.proposal) AND NOT EXISTS (SELECT 1 FROM runtime_events e
                WHERE e.task_id=t.id AND e.type='material_scope_reset')
        WHERE {where}
        ORDER BY t.updated_at DESC,t.id DESC LIMIT ?''', params).fetchall()
    has_more = len(rows) > limit
    return rows[:limit], has_more


def verified_delivery(db, task, revision):
    """Use the final decision for this input, never a previous repair attempt or worker."""
    row = db.execute("""SELECT d.detail FROM runtime_events d
        JOIN runtime_model_calls m ON m.id=json_extract(d.detail,'$.model_call_id')
            AND m.task_id=d.task_id AND m.session_id=d.session_id
        JOIN runtime_events e ON e.id=m.input_event_id AND e.type='user_message'
        WHERE d.task_id=? AND d.type='delivery_checked' AND json_extract(e.detail,'$.task_revision')=?
          AND e.id>coalesce((SELECT max(id) FROM runtime_events WHERE task_id=d.task_id AND type='material_scope_reset'),0)
        ORDER BY d.id DESC LIMIT 1""", (task, revision)).fetchone()
    if not row:
        return DeliveryCheck()
    data = json.loads(row[0])
    return DeliveryCheck(tuple(data['matched']), tuple(data['missing']), tuple(data.get('invalid', ())))


def superseded_office_snapshots(db, task, revision):
    """办公快照是整个交付区而非增量；已核验的新快照也反映主动移除的临时文件。"""
    check = verified_delivery(db, task, revision)
    if not check.matched or check.missing or check.invalid:
        return set()
    verified = {number for _, number in check.matched}
    rows = db.execute("""SELECT a.id,a.session_id,m.input_event_id,m.id
        FROM runtime_artifacts a JOIN runtime_script_snapshots b ON b.artifact_id=a.id
        JOIN runtime_script_environments v ON v.tool_record_id=b.tool_record_id
        JOIN runtime_tool_calls c ON c.id=b.tool_record_id AND c.task_id=a.task_id AND c.session_id=a.session_id
        JOIN runtime_model_calls m ON m.id=c.model_call_id
        JOIN runtime_events e ON e.id=m.input_event_id AND e.type='user_message'
        WHERE a.task_id=? AND a.status='ready' AND json_extract(e.detail,'$.task_revision')=?
            AND json_extract(v.environment,'$.office_image') IS NOT NULL ORDER BY a.id DESC""", (task, revision))
    covered, drafts = set(), set()
    for number, session, event, call in rows:
        key = session, event, call
        if number in verified:
            covered.add(key)
        elif key in covered:
            drafts.add(number)
    return drafts


def revision_artifacts(db, task, revision, *, include_questions=False):
    # Explicitly matched evidence can span a clarification or repair. Other historical
    # files stay presentation-only, and only on the original question chain.
    matched = [artifact for _, artifact in verified_delivery(db, task, revision).matched] if revision > 1 else []
    prior = []
    if include_questions and revision > 1:
        history = db.execute("""SELECT json_extract(e.detail,'$.task_revision'),m.stop_reason
            FROM runtime_model_calls m JOIN runtime_events e ON e.id=m.input_event_id AND e.task_id=m.task_id
            WHERE m.task_id=? AND m.session_id=(SELECT max(id) FROM runtime_sessions WHERE task_id=? AND role='executor')
            AND e.type='user_message' AND json_extract(e.detail,'$.task_revision')<? ORDER BY m.id DESC""",
            (task, task, revision))
        for number, reason in history:
            if reason != 'user_input_required' or number != revision - len(prior) - 1:
                break
            prior.append(number)
    # 文件快照沿工具调用回溯输入；不要按文件名或任务最新版本猜测归属。
    rows = db.execute('''SELECT a.id,a.kind,a.version,a.status,a.created_at,f.path,
            CASE WHEN b.artifact_id IS NOT NULL THEN (
                SELECT json_extract(h.detail,'$.path') FROM runtime_events h
                WHERE h.task_id=a.task_id AND h.type='project_artifact_archived'
                    AND json_extract(h.detail,'$.artifact_id')=a.id ORDER BY h.id DESC LIMIT 1
            ) END AS exported_path,
            json_extract(e.detail,'$.task_revision') AS revision
        FROM runtime_artifacts a
        LEFT JOIN runtime_file_snapshots f ON f.artifact_id=a.id
        LEFT JOIN runtime_script_snapshots b ON b.artifact_id=a.id
        LEFT JOIN runtime_tool_calls c ON c.id=coalesce(f.tool_record_id,b.tool_record_id)
            AND c.task_id=a.task_id AND c.session_id=a.session_id AND c.status='ok'
        LEFT JOIN runtime_model_calls m ON m.id=c.model_call_id AND m.task_id=a.task_id
        JOIN runtime_events e ON e.task_id=a.task_id AND e.session_id=a.session_id AND
            ((a.kind='runtime_response' AND e.type='artifact_written' AND json_extract(e.detail,'$.artifact_id')=a.id)
             OR (e.id=m.input_event_id AND e.type='user_message'))
        WHERE a.task_id=? AND a.status IN ('ready','accepted')
            AND (json_extract(e.detail,'$.task_revision')=? OR a.id IN (SELECT value FROM json_each(?)) OR (a.kind='runtime_file'
                AND json_extract(e.detail,'$.task_revision') IN (SELECT value FROM json_each(?))))
            AND e.id>coalesce((SELECT max(id) FROM runtime_events WHERE task_id=? AND type='material_scope_reset'),0)
        ORDER BY a.id DESC''', (task, revision, json.dumps(matched), json.dumps(prior), task))
    results = {}
    for row in rows:
        item = dict(row)
        path = item.pop('path')
        # 容器快照可能是 ZIP，用户实际收到的是导出的文档。保留快照身份与权限。
        exported = item.pop('exported_path')
        if exported:
            item['name'] = Path(exported).name
        if item['revision'] in prior:
            item['before_question'] = True
        if path:
            item['name'] = Path(path).name
        results.setdefault(path or row['id'], item)
    if sum(a['kind'] == 'runtime_script_bundle' for a in results.values()) > 1:
        drafts = superseded_office_snapshots(db, task, revision)
        return [a for a in results.values() if a['id'] not in drafts]
    return list(results.values())


def result_evidence(db, task, artifacts):
    """仅在已核实的当前要求版本内区分归档和正式验收。"""
    if not artifacts:
        return ''
    notes = []
    files = [a['id'] for a in artifacts if a.get('name')]
    if files:
        states = deliveries.archive_states(db, [task])
        saved = sum(states.get((task, key), (None,))[0] in ('saved', 'separate') for key in files)
        notes.append('文件已归档' if saved == len(files) else f'已核实归档 {saved}/{len(files)} 份文件')
    accepted = {row[0] for row in db.execute("""SELECT a.id FROM runtime_events e JOIN runtime_artifacts a
        ON a.id=json_extract(e.detail,'$.artifact_id') AND a.task_id=e.task_id AND a.session_id=e.session_id
        WHERE e.task_id=? AND e.type='artifact_accepted'""", (task,))}
    # 同一要求可能重跑过，旧回复通过不代表新回复已验收。
    response = next((a['id'] for a in artifacts if a['kind']=='runtime_response'), None)
    if response in accepted:
        notes.append('本版回复有正式验收记录')
    if count := len(accepted.intersection(files)):
        notes.append(f'{count} 份文件有正式验收记录')
    if response not in accepted and not accepted.intersection(files):
        notes.append('未查到本版正式验收记录')
    return ' · '.join(notes)


def _activity_metrics(db, row, item):
    task = row['id']
    tools = db.execute('''SELECT count(*) AS calls FROM runtime_tool_calls WHERE task_id=?
        AND status NOT IN ('proposed','denied')''', (task,)).fetchone()
    item['tool_calls'] = tools['calls']
    # Never expose arguments or output in a background activity indicator.
    if tools['calls']:
        recent = db.execute("""SELECT c.tool,c.status FROM runtime_tool_calls c
            JOIN runtime_sessions s ON s.id=c.session_id AND s.task_id=c.task_id
            WHERE c.task_id=? AND s.attempt_id=? AND c.status NOT IN ('proposed','denied')
            ORDER BY c.id DESC LIMIT 12""", (task, row['attempt_id'])).fetchall()
        item['recent_tools'] = [dict(call) for call in reversed(recent)]
    usage = task_usage(db, task)
    item['usage'] = usage['total']
    if clock := usage['timeline']:
        item['timing'] = {key:value for key,value in clock.items() if key != 'segments'}


def _card(db, row, owner):
    item = {key:row[key] for key in ('id', 'status', 'created_at', 'updated_at', 'latest_receipt', 'first_receipt',
            'origin', 'permission_state', 'input_revision', 'desired_revision', 'applied_revision', 'result_revision',
            'work_display', 'execution_priority', 'attempt_id', 'block_reason')}
    item['source_session_id'] = row['source_session']
    # 工作台是全局成果视图，但要求修改仍须在任务来源会话完成，避免把
    # 当前会话的补充误写入另一会话的任务上下文。这里返回展示层能力提示，
    # 最终提交仍由 requirements 接口用 edit_base 重新校验。
    item['can_edit_requirements'] = bool(
        owner == row['source_session'] and editable_status(row['status'], row['block_reason']) and
        row['permission_state'] in ('declared', 'authorized')
    )
    if row['permission_state'] in ('declared', 'authorized', 'expired'):
        _activity_metrics(db, row, item)
    if row['permission_state'] not in ('declared', 'authorized'):
        return dict(item, restricted=True)
    task = row['id']
    route = db.execute("""SELECT json_extract(e.detail,'$.alias') AS alias,
        json_extract(e.detail,'$.reason') AS reason, json_extract(e.detail,'$.explicit') AS explicit
        FROM runtime_events e JOIN runtime_tasks t ON t.id=e.task_id
        JOIN runtime_sessions s ON s.id=e.session_id
        WHERE e.task_id=? AND ((e.type='skill_route_recommended' AND json_extract(e.detail,'$.version')=t.skill_version)
          OR (t.skill_version IS NULL AND e.type='skill_activated' AND s.attempt_id=?))
        ORDER BY e.id DESC LIMIT 1""", (task, row['attempt_id'])).fetchone()
    if route and route['alias']:
        item['skill_route'] = dict(route)
    if row['presentation'] and row['desired_revision'] == row['applied_revision']:
        notice = int(row['presentation'].split(':')[0])
        view = db.execute('''SELECT x.state,x.reply,n.artifact,n.receipt FROM work_presentations x
            JOIN work_notice_state n ON n.message=x.notice JOIN main_conversation_messages m ON m.id=n.receipt
            WHERE x.notice=? AND m.session_id=? AND x.state!='fallback' ''', (notice, owner)).fetchone()
        if view:
            item['presentation'] = dict(view)
    item.update(title=row['title'], summary=row['summary'], project=Path(row['directory']).name if row['directory'] else None)
    steps = db.execute('''SELECT step_key,title,status FROM runtime_task_steps
        WHERE task_id=? AND attempt_id=? AND status!='superseded' ORDER BY step_order,id''',
        (task, row['attempt_id'])).fetchall()
    item['steps'] = [dict(step) for step in steps]
    if row['status'] == 'blocked':
        item['authorization_rejected'] = bool(db.execute('''SELECT 1 FROM runtime_events e
            JOIN runtime_sessions s ON s.id=e.session_id AND s.task_id=e.task_id
            WHERE e.task_id=? AND s.attempt_id=? AND e.type='initial_authorization_rejected'
            AND e.id>(SELECT coalesce(max(id),0) FROM runtime_events WHERE task_id=e.task_id AND type='user_message')
            LIMIT 1''', (task,row['attempt_id'])).fetchone())
        if row['block_reason'] in QUESTION_BLOCKERS:
            question = db.execute('''SELECT m.content
                FROM runtime_sessions s
                JOIN runtime_messages m ON m.session_id=s.id
                WHERE s.task_id=? AND s.role='executor'
                  AND m.role='assistant' AND m.name='work_question'
                  AND m.id > coalesce((SELECT max(u.id) FROM runtime_messages u
                      WHERE u.session_id=s.id AND u.role='user'), 0)
                ORDER BY s.attempt DESC, m.id DESC LIMIT 1''', (task,)).fetchone()
            if question:
                item['pending_question'] = question['content']
                item['question'] = question_view(question['content'])
                if 'title' in item['question']:
                    item['question_title'] = item['question']['title']
    recovery = db.execute("""SELECT e.type,json_extract(e.detail,'$.action') AS action,json_extract(e.detail,'$.verified') AS verified,
            json_extract(e.detail,'$.tool') AS tool FROM runtime_events e
        JOIN runtime_sessions s ON s.id=e.session_id AND s.task_id=e.task_id
        WHERE e.task_id=? AND s.attempt_id=? AND e.type IN ('tool_recovery','user_message')
        ORDER BY e.id DESC LIMIT 1""", (task, row['attempt_id'])).fetchone()
    if recovery and recovery['type'] == 'tool_recovery':
        action = recovery['action']
        if action == 'resumed' and not recovery['verified']:
            action = 'corrected'  # Legacy events described the read, not the delivery.
        # The existing short labels for correct/replan describe a read, not a write or remote operation.
        item['tool_recovery'] = ('tool_' + action if recovery['tool'] != 'read' and action in {'correct','replan'}
                                 else action)
    item['artifacts'] = (revision_artifacts(db, task, row['result_revision'], include_questions=True)
                         if row['result_revision'] else [])
    if (row['status'] in {'failed', 'blocked', 'interrupted', 'awaiting_user', 'context_limit', 'output_limit'}
            and row['applied_revision'] and row['applied_revision'] != row['result_revision']):
        files = [a for a in revision_artifacts(db, task, row['applied_revision'], include_questions=True)
                 if a['kind'] == 'runtime_file']
        if files:
            item['partial_files'] = files
    return item


def snapshot(db, owner, known, runtime, *, statuses=(), query=None,
             before_updated_at=None, before_task_id=None, limit=4096, watermark=None):
    current = work_sync.watermark(db, owner, statuses, query, limit)
    if watermark is not None and before_updated_at is None and watermark == current:
        return dict(version=1, session_id=owner, scope='global', unchanged=True, watermark=current)
    if watermark is not None and before_updated_at is not None and watermark != current:
        return dict(version=1, session_id=owner, scope='global', reset=True)
    rows, has_more = _index(db, owner, statuses=statuses, query=query,
                            before_updated_at=before_updated_at,
                            before_task_id=before_task_id, limit=limit)
    visible = {r['id'] for r in rows}
    changed = []
    dependencies = runtime.dependencies.statuses(db, visible)
    # A cursor delimits the page, not the set of accessible prerequisites. Resolve
    # only referenced rows outside this page, using the same visibility rules.
    readable = {r['id'] for r in rows if r['permission_state'] in ('declared', 'authorized')}
    missing = sorted({ref['task_id'] for deps in dependencies.values() for ref in deps.get('depends_on', ())} - visible)
    for start in range(0, len(missing), 4096):
        sources, _ = _index(db, owner, statuses=statuses, query=query, task_ids=missing[start:start+4096])
        readable.update(r['id'] for r in sources if r['permission_state'] in ('declared', 'authorized'))
    for row in rows:
        deps = dependencies.get(row['id'], {})
        # 版本含权限、入队和上下游变化，不能只比较任务更新时间。
        links = [ref['task_id'] for ref in deps.get('depends_on', ()) if ref['task_id'] in readable]
        revision = sha256(json.dumps([owner, tuple(row), deps, links], sort_keys=True).encode()).hexdigest()
        if known.get(str(row['id'])) == revision:
            continue
        item = _card(db, row, owner)
        if item.get('timing', {}).get('phase') == 'queued':
            item['wait_reason'] = runtime.execution_wait_reason(row['id'], db=db)
        if row['status'] == 'blocked' and row['permission_state'] == 'declared':
            item['initial_authorization'] = runtime.initial_authorization_binding(db, row['source_session'], row['id'])
        if deps and not item.get('restricted'):
            item['dependency_status'] = deps['dependency_status']
            item['depends_on'] = links
        changed.append(dict(item, revision=revision))
    next_before = None
    if has_more and rows:
        next_before = dict(updated_at=rows[-1]['updated_at'], task_id=rows[-1]['id'])
    return dict(version=1, session_id=owner, scope='global', watermark=current, as_of=datetime.now(timezone.utc).isoformat(),
                order=[r['id'] for r in rows], changed=changed, has_more=has_more,
                next_before=next_before, notices=work_notices.page(db),
                suggestions=work_proactivity.evaluate(db, rows, limit=6, owner=owner))
