"""工作进展只路由和展示摘要，执行及权限留给 Runtime。"""
import os
import re

from datetime import datetime, timedelta
from pathlib import Path
from hashlib import sha256
import json

from .conversation_hardening import ConversationLedger
from .work_rules import project_directory
from .project_work import ProjectWork
from ..adapters.pi.runner import provider_failure_message
from ..persistence.database import StateConflict
from ..persistence.repositories.work_outcome import failure_detail
from ..persistence.repositories.work_identity import linked_receipts
from ..persistence.repositories.work_snapshot import revision_artifacts, result_evidence


def work_failure_message(reason):
    """回执和进度共用已核实的 Runtime 原因，不展示原始异常内容。"""
    messages = {
        'cancelled': '已按要求取消，未继续执行。',
        'cancelled_unverified': '已停止后续工作。停止前有操作已发出，但还没收到结果。请先核对是否生效，系统不会自动重试。',
        'permission_revoked': '任务授权已撤销，已停止后续请求。',
        'permission_expired': '任务授权已过期，已停止后续请求。',
        'project_trust_revoked': '原目录授权已失效，请重新核对目录。',
        'command_not_authorized': '命令不在当前任务允许的执行范围内，未运行。请核对工作目录和命令范围。',
        'tool_requests_denied': '这次请求的操作都没获准执行。',
        'permission_not_authorized': '操作未获授权，请打开任务核对权限和操作范围。',
        'unattended_permission_blocked': '后台操作未获授权，请打开任务核对被拦截的操作。',
        'dependency_output_conflict': '前置任务对同一文件交付了不同版本，未自动合并。请指定要采用的版本后重新交代汇总任务。',
        'dependency_unavailable': '前置任务未完成、已变化或结果不可用，未执行本项。请核对后重新指定来源。',
        'question_deferred': '已按你的要求暂停，回答原问题后继续。',
        'user_input_required': '还缺一点信息，补充后才能继续。',
        'file_delivery_missing': '还没有生成可交付的全部文件。',
        'user_confirmed_failed': '已核实有操作失败，未自动重试。',
        'tool_result_missing': '没有收到操作结果，暂时无法判断是否已经生效。为避免重复操作，先别再次提交。',
        'read_requires_absolute_path': '读取路径不是绝对路径，未能读取目标文件。',
        'read_path_not_found': '指定文件不存在，没能读取内容。可以直接把文件拖进对话，或告诉我新的位置。',
        'read_target_is_directory': '读取目标是目录而不是文件，未能继续读取。',
        'read_target_not_regular_file': '读取目标不是普通文件，未能继续读取。',
        'read_path_unresolvable': '读取路径无法解析或检查，未能继续读取。',
        'path_outside_authorized_roots': '读取目标超出当前任务获准的目录范围。',
        'path_outside_authorized_files': '读取目标超出当前任务获准的文件范围。',
        'docker_sandbox_failed': '沙箱执行或交付校验失败，请核对沙箱配置和授权。',
        'docker_sandbox_timeout': '沙箱等待或执行超时，请核对操作记录后再决定是否重试。',
        'project_check_failed': '项目检查未完成，请核对输入、授权和沙箱状态。',
        'tool_hook_failed': '工具检查失败，未执行该操作。',
        'tool_policy_timeout': '工具权限核对超时。',
        'tool_policy_unavailable': '暂时无法核对工具权限。',
        'skill_load_failed': '未能加载任务所需的 Skill，请核对安装版本和资源完整性。',
        'skill_dependencies': '所需的 Skill 或依赖未通过检查，请核对版本和配套资源。',
        'tool_execution_failed': '这次操作没有成功，暂时无法确定具体原因。',
        'edit_checkpoint_unavailable': '当前任务没有可核验的目标版本或连续编辑记录，或有操作尚未核实。未撤销文件。',
        'edit_checkpoint_changed': '文件已变化或无法逐字恢复。已保留当前文件，未执行撤销。',
        'tool_recovery_exhausted': '已经尝试了几次，但这一步仍然没成功。我停了下来，避免重复操作。',
        'tool_budget_exhausted': '工具调用额度已用完。',
        'tool_proposal_limit': '工具请求次数已达上限。',
        'web_approval_not_granted': '联网请求未获授权。',
        'overwrite_requires_explicit_authorization': '覆盖文件需要单独确认。',
        'context_limit': '已达到上下文上限，请缩小材料范围。',
        'context_compaction_blocked': '对话太长，暂时没能压缩到模型可以处理的长度。',
        'model_budget': '模型请求额度已用完，剩下的工作要等额度恢复后才能继续。',
        'model_timeout': '模型请求超时，没能拿到最终答复。之前的操作可能已经生效。',
        'output_limit': '已达到模型输出上限，未生成完整结果。',
        'max_turns': '已达到任务轮次上限，剩下的步骤没能继续。',
    }
    return messages.get(reason) or provider_failure_message(reason)


DISPLAY_POLICIES = {'pin': 'pinned', 'expand': 'expanded', 'collapse': 'auto'}
PRIORITY_ACTIONS = {'priority_high': 1, 'priority_normal': 0, 'priority_low': -1}
PRIORITY_LABELS = {1: '高', 0: '普通', -1: '低'}
ACTIONS = {
    **{key: (f'设为{PRIORITY_LABELS[level]}优先级', None) for key, level in PRIORITY_ACTIONS.items()},
    'deny_tool': ('拒绝授权', {'blocked'}),
    'pin': ('固定展示', None),
    'expand': ('展开', None),
    'collapse': ('收起', {'completed', 'succeeded'}),
    'pause': ('暂停', {'running', 'pending'}),
    'resume': ('继续', {'paused'}),
    'retry': ('重试', {'blocked', 'failed', 'interrupted', 'cancelled', 'completed'}),
    'cancel': ('取消', {'paused', 'running', 'pending', 'blocked', 'awaiting_user'}),
    'update': ('补充要求', {'completed', 'running'}),
    'focus': ('设为当前工作', {'running', 'paused', 'pending', 'blocked', 'awaiting_user', 'failed', 'interrupted'}),
}
ATTENTION = {'paused', 'blocked', 'awaiting_user', 'failed', 'interrupted', 'context_limit', 'output_limit', 'iteration_limit'}
TERMINAL = {'completed', 'cancelled', 'succeeded'}


def _topic_candidates(text, rows, runtime):
    # 只收窄待用户确认的候选，不据相似度决定执行对象。
    topic = re.sub(r'任务|工作|一下|帮我|之前|那个|这个|取消|暂停|继续|重试|补充要求|设为当前', ' ', text)
    terms = runtime.reference_terms(topic)
    matches = [row for row in rows if terms.intersection(runtime.reference_terms(row['title']))]
    return matches or rows


def workspace_rows(rows, workspace, runtime, current_directory, aliases, *, local_text=None):
    # 只匹配可见任务。绝对路径和短名的优先级与
    # ProjectWork.resolve 一致，别名未命中可见工作时不能退回另一个目录的同名末段。
    path = Path(workspace)
    if workspace == '当前目录':
        directory = str(current_directory) if current_directory else None
    elif path.is_absolute():
        directory = str(path)
        # 只为本机原文明示的绝对路径解析链接，不探测渠道或模型补出的路径。
        # 已登记的路径保留历史查询能力；执行时仍由 ProjectWork 复核绑定和信任。
        if (rows and local_text and workspace in local_text
                and not any(row.get('directory') == directory for row in rows)):
            try:
                directory = str(project_directory(path))
            except StateConflict:
                return []
    else:
        name = workspace.rstrip(os.sep + (os.altsep or ''))
        alias = aliases.get if aliases is not None else runtime.project_alias
        directory = alias(workspace)
        if directory is None and name != workspace:
            directory = alias(name)
        if directory is None:
            if len(path.parts) != 1 or name != path.name or name == '..':
                return []
            return [row for row in rows if (row.get('project_label') or Path(row.get('directory') or '').name) == name]
    return [row for row in rows if directory and row.get('directory') == directory]


def control_revision(action, row):
    if action in DISPLAY_POLICIES:
        return f"{row['updated_at']}:{row['work_display']}"
    if action == 'deny_tool':
        request = row.get('authorization_request')
        return f"{row['updated_at']}:{row['session_id']}:{request['id']}" if request else None
    return row['updated_at']


def _current_blocker(db, task_id):
    last = db.execute('SELECT reason FROM runtime_attempts WHERE task_id=? ORDER BY number DESC LIMIT 1',
                      (task_id,)).fetchone()
    reason = last[0] if last else None
    if reason in {'overwrite_requires_explicit_authorization', 'permission_not_authorized'} and db.execute(
            "SELECT 1 FROM runtime_permissions WHERE task_id=? AND state='revoked'", (task_id,)).fetchone():
        return 'permission_revoked'
    return reason


def _abbreviated_topic(term, title):
    # 只读查询允许省略标题中间的修饰语，两端各至少两个字符且必须按原顺序完整匹配。
    title = title.partition('\n')[0].casefold()
    for split in range(2, len(term) - 1):
        start = title.find(term[:split])
        if start >= 0 and title.find(term[split:], start + split) >= 0:
            return True
    return False


_ORDINAL = re.compile(r'第[一二三四五六七八九十百零〇0-9]+[期版卷章节轮批次集册季篇]')


def _ordinal_alias(term):
    # 只读查询允许完整序号前置或后置，不丢弃序号，也不任意交换词序。
    matches = list(_ORDINAL.finditer(term))
    if len(matches) != 1:
        return None
    marker = matches[0]
    before, after = term[:marker.start()], term[marker.end():]
    if (before and after) or len(before or after) < 2:
        return None
    return after + marker.group() + before


def _topic_rows(rows, target, text, shared_topics, *, query=False):
    term = target.casefold()
    # 模型概括不参与控制目标选择，查询时保留同名候选。
    fields = ['title', 'project_label']
    if query and term in text.casefold() and len(term) >= 2:
        fields.extend(('display_title', 'goal_summary'))
    exact = [row for row in rows if any(term in (row.get(k) or '').partition('\n')[0].casefold() for k in fields)]
    # 共同要求仅用于原文定位，不带入回执或执行输入。
    if not exact and shared_topics and len(target) >= 2 and term in text.casefold():
        exact = [t for t in rows if any(term in part.casefold() for part in shared_topics.get(t['id'], ()))]
    if not exact and query and len(term) >= 4 and term in text.casefold():
        if alias := _ordinal_alias(term):
            moved = [row for row in rows if any(alias in (row.get(k) or '').partition('\n')[0].casefold() for k in fields)]
            if moved:
                return moved
        return [t for t in rows if _abbreviated_topic(term, t['title'])]
    return exact


# 只读查询允许一组编号共用“号任务”后缀。“第 N 项”是展示顺序，不是任务 ID。
_QUERY_TASK_GROUP = re.compile(
    r'第\s*[1-9][0-9]{0,18}(?:\s*(?:号\s*)?[、,，和与及]\s*(?:第\s*)?[1-9][0-9]{0,18})*\s*号\s*(?:任务|工作)'
)


def _query_references(text):
    def expand(match):
        return ' '.join('#' + value for value in re.findall(r'[0-9]+', match[0]))

    return _QUERY_TASK_GROUP.sub(expand, text)


def preview(text, tasks, runtime, *, suggestion, route=None, current_directory=None, aliases=None,
            shared_topics=None, local_owner=None):
    """Only resolve a model-supplied selector against the authorized task snapshot."""
    intent = suggestion
    topics = None
    recent_count = None
    missing_topics = 0
    rows = [] if intent in {'create', 'approve'} else [dict(t) for t in tasks]
    if route and route.workspace:
        # 只比较已可见任务的绑定，不访问模型提出的路径，也不把本机路径返回给渠道。
        workspace = route.workspace.strip()
        if workspace not in text:
            rows = []
        else:
            rows = workspace_rows(rows, workspace, runtime, current_directory, aliases,
                                  local_text=text if local_owner is not None else None)
    for row in rows:
        row.pop('directory', None)
    if route:
        target = route.target.strip()
        scope = route.scope
        # 编号来自本项原文，不让模型漏填或只返回首项时把查询扩大到整个工作区。
        query = intent in {'inspect', 'summarize'}
        references = _query_references(text) if query else text
        numbers = set(re.findall(r'[#＃]([1-9][0-9]*)', references))
        topics = route.topics if query else None
        if query and not numbers and not topics:
            recent_count = getattr(route, 'recent_count', None)
        if numbers and not topics:
            rows = [t for t in rows if str(t['id']) in numbers]
            if intent in {'inspect', 'summarize'}:
                target = ''
                scope = None  # 明示编号优先于推断的相对位置。
        elif not topics and (intent in ACTIONS or not target):
            folded = text.casefold()
            named = [t for t in rows if t.get('title') and t['title'].casefold() in folded]
            # 用户引用工作台标题时允许提案包含修饰语。仅收窄本机确认预览，
            # 不把模型生成的标题当作执行凭据，也不接受用户没说过的目标。
            if not named and intent in ACTIONS and local_owner is not None and target.casefold() in folded:
                named = [t for t in rows if len(label := (t.get('display_title') or '').strip().casefold()) >= 3
                         and label in folded and (label in target.casefold() or target.casefold() in label)]
                if named:
                    target = ''
            if named:
                rows = named
            elif (intent in ACTIONS and not target and not route.workspace and not route.state
                  and route.days_ago is None and route.scope in (None, 'all')):
                rows = _topic_candidates(text, rows, runtime)
        if target:
            if intent in ACTIONS and target.casefold().replace('＃', '#') not in text.casefold().replace('＃', '#'):
                rows = []
            number = re.fullmatch(r'(?:任务\s*)?[#＃]?([1-9][0-9]{0,18})', target)
            if number:
                rows = [t for t in rows if t['id'] == int(number[1])]
            else:
                exact = _topic_rows(rows, target, text, shared_topics if not numbers else None,
                                    query=intent in {'inspect', 'summarize'})
                if exact:
                    rows = exact
                elif intent in ACTIONS:
                    # The model may shorten a user-provided topic while retaining
                    # the target in the original text. Do not execute on similarity;
                    # use stable-term intersection only to produce confirmation
                    # candidates. An empty intersection remains empty.
                    target_terms = runtime.reference_terms(target)
                    # 数量等短词可能撞上无关标题。共同要求只接受较长的连续原词，
                    # 同时命中时仅预览最长的匹配，仍由用户逐项确认。
                    matches = []
                    threshold = 1
                    for row in rows:
                        terms = target_terms & runtime.reference_terms(row.get('title') or '')
                        if shared_topics and not numbers:
                            for part in shared_topics.get(row['id'], ()):
                                common = target_terms & runtime.reference_terms(part)
                                terms.update(term for term in common if len(term) >= 3)
                                longest = max(map(len, common), default=0)
                                if longest >= 3:
                                    threshold = max(threshold, longest)
                        matches.append((row, max(map(len, terms), default=0)))
                    rows = [row for row, score in matches if score >= threshold]
                else:
                    rows = []
        if route.days_ago is not None:
            day = datetime.now().date() - timedelta(days=route.days_ago)
            rows = [t for t in rows if datetime.fromisoformat(t['updated_at']).astimezone().date() == day]
        # Locate the referent before state filtering: never substitute another actionable task.
        if topics:
            # 编号只能来自本项原文；从主题匹配文本中移除编号，避免按数字误查标题。
            selected = {t['id'] for t in rows if str(t['id']) in numbers}
            named_text = re.sub(r'(?:任务\s*)?[#＃][1-9][0-9]*', ' ', references).casefold()
            for topic in dict.fromkeys(t.strip().casefold() for t in topics):
                if topic in numbers or re.fullmatch(r'(?:任务\s*)?[#＃][1-9][0-9]*', topic):
                    continue
                matches = _topic_rows(rows, topic, text, shared_topics, query=True) if topic in named_text else []
                if not matches:
                    missing_topics += 1
                selected.update(t['id'] for t in (matches if scope == 'all' else matches[:1]))
            rows = [t for t in rows if t['id'] in selected]
        elif scope == 'focused':
            rows = [t for t in rows if t.get('focused')]
        elif scope == 'previous':
            rows = sorted((t for t in rows if t.get('focus_order') and not t.get('focused')),
                          key=lambda t: t['focus_order'], reverse=True)[:1]
        elif scope == 'latest' and recent_count is None:
            rows = rows[:1]
        if route.state == 'active':
            rows = [t for t in rows if t['status'] not in TERMINAL]
        elif route.state == 'attention':
            rows = [t for t in rows if t['status'] in ATTENTION or t.get('needs_decision')]
        elif route.state:
            rows = [t for t in rows if t['status'] == route.state]
    if recent_count is not None:
        # 最近 N 项是明确的查询集合，不能用更早的完成项替换集合内未完成的工作。
        rows = rows[:recent_count]
    if intent == 'summarize':
        if route and (numbers or recent_count) and any(t['status'] != 'completed' for t in rows):
            intent = 'inspect'
        else:
            rows = [t for t in rows if t['status'] == 'completed']
    if intent == 'retry' and route and not (numbers or route.target.strip() or route.scope in {'focused', 'previous', 'latest'}):
        # 不把没有指明对象的失败重试扩大为重做所有历史工作。
        rows = [t for t in rows if t['status'] in {'failed', 'interrupted'}]
    if intent == 'deny_tool':
        rows = [t for t in rows if t.get('authorization_request')]
        for row in rows:
            row['control_revision'] = control_revision(intent, row)
    if intent in DISPLAY_POLICIES:
        rows = [t for t in rows if t['mode'] == 'interactive']
        for row in rows:
            # 展示偏好不改变执行时间，单用 updated_at 无法识别另一入口的展示变更。
            row['control_revision'] = control_revision(intent, row)
    if intent in ACTIONS and (states := ACTIONS[intent][1]):
        rows = [t for t in rows if t['status'] in states]
    retry_blocker = None
    if intent == 'retry' and any(t['status'] == 'blocked' for t in rows):
        selected = rows[0]['id'] if len(rows) == 1 else None
        with runtime.store.session() as db:
            rows = [t for t in rows if t['status'] != 'blocked' or runtime.blocked_retry_ready(t['id'], db=db)]
            if not rows and selected is not None:
                reason = work_failure_message(_current_blocker(db, selected))
                retry_blocker = f'任务 #{selected} 仍受阻，未重试。' + (reason or '请查看原回执和待处理事项。')
    with_results = sum(t["has_artifacts"] for t in rows)
    count = len(rows)
    mixed_limit = count > 8 and topics and numbers
    if mixed_limit:
        # 先为点名的编号预留展示位置，其余位置按最近更新选取。
        keep = {t['id'] for t in sorted(rows, key=lambda t: str(t['id']) not in numbers)[:8]}
        rows = [t for t in rows if t['id'] in keep]
    else:
        rows = rows[:8]
    # 先选择最近的候选，再在同一会话中按派发顺序展示，不改变控制和焦点语义。
    if route and numbers and intent in {'inspect', 'summarize'} and all(t.get('dispatch_sequence') for t in rows):
        rows.sort(key=lambda item: item['dispatch_sequence'])
    for task in rows:
        plan = runtime.resume_plan(task['id'])
        failures = runtime.project_archive_failures(task['id'])
        if failures:
            task['archive_warning'] = '文件保存冲突' if any(f.get('conflict') for f in failures) else '文件保存失败'
        task['resume_state'] = plan['status']
        task['blocker'] = (plan['next_step'] or {}).get('failure_category')
        task['step_count'] = plan['total_count']
        task['completed_steps'] = [step['title'] for step in plan['steps'] if step['status'] == 'completed'][-3:]
        task['steps_done'] = plan['completed_count']
        task['next_step'] = (plan['next_step'] or {}).get('title')
        task['deliveries'] = [{'artifact_id': d['artifact_id'], 'channel': d['channel_text'],
                               'status': '已保存在本机' if d['channel']=='local' and d['status']=='sent' else d['status_text'],
                               'version': d['version'], 'created_at': d['started_at'], 'target': d['target'] if d['channel']=='local' else d['channel_text']}
                              for d in runtime.delivery_summary(task['id'])[-3:]]
    if rows:
        with runtime.store.session() as db:
            for row in rows:
                row['artifacts'] = [dict(a) for a in db.execute('''SELECT id,version,kind,created_at,status FROM runtime_artifacts
                    WHERE task_id=? AND kind IN ('runtime_response','runtime_file') ORDER BY id DESC LIMIT 3''', (row['id'],))]
                row['archived_result'] = row['status'] == 'completed'
                if row['status'] == 'running':
                    row['execution_wait_reason'] = runtime.execution_wait_reason(row['id'], db=db)
                if dependency := runtime.dependencies.status(row['id'], db=db):
                    row.update(dependency)
                row['task_scope'] = f"task:{row['id']}"
                if row['status'] in ATTENTION:
                    reason = _current_blocker(db, row['id'])
                    if not row['blocker'] or reason == 'permission_revoked':
                        row['blocker'] = reason
                # 任务卡片需要直接给出可读的失败摘要；内部 failure_category 只用于
                # 控制和诊断，不能要求普通用户打开详情或认识内部错误码。
                if row.get('blocker'):
                    row['blocker_text'] = work_failure_message(row['blocker']) or '这次没能完成，暂时无法确定原因。'
    if rows and intent in {'inspect', 'summarize'}:
        with runtime.store.session() as db:
            for row in rows:
                if local_owner is not None:
                    if (row.get('blocker') and row['status'] in ATTENTION
                            and linked_receipts(db, local_owner, row['id'])
                            and runtime.permission_broker(row['id'], db=db).effective_state in {'declared', 'authorized'}):
                        row['blocker_text'] = (failure_detail(db, row['id'], row['status'], row['blocker'],
                                                              fallback=row['blocker_text'])
                                               or row['blocker_text'])
                    drafts = runtime.inputs.draft_summary(db, row['id'], local_owner)
                    if drafts:
                        row['draft_summary'] = drafts
                boundary = db.execute('''SELECT type FROM runtime_events WHERE task_id=? AND session_id=?
                    AND type IN ('worker_rotated','material_scope_reset') ORDER BY id DESC LIMIT 1''',
                    (row['id'], row.get('session_id'))).fetchone()
                if boundary:
                    row['worker_transition'] = boundary[0]
                if row['status'] == 'completed':
                    access = runtime.permission_broker(row['id'], db=db).effective_state
                    if access not in {'declared', 'authorized'}:
                        if local_owner is not None and row.get('latest_version') and access in {'revoked', 'expired'}:
                            row['excerpt_restriction'] = access
                        continue
                    if (local_owner is not None and intent == 'inspect' and row.get('result_revision')
                            and linked_receipts(db, local_owner, row['id'])):
                        artifacts = revision_artifacts(db, row['id'], row['result_revision'])
                        row['result_evidence'] = result_evidence(db, row['id'], artifacts)
                        row['result_files'] = [' '.join(item['name'].splitlines()) for item in artifacts
                                               if item.get('name')][:5]
                    # 只展示当前 Worker 登记的最后一份回复，不把中断片段或旧稿当成最新成果。
                    answer = db.execute("""SELECT substr(m.content,1,241),a.status,a.version
                        FROM runtime_artifacts a JOIN runtime_messages m ON m.session_id=a.session_id
                          AND a.content_ref='runtime-message://' || m.id AND m.role='assistant'
                        WHERE a.task_id=? AND a.session_id=? AND a.kind='runtime_response'
                        ORDER BY a.id DESC LIMIT 1""", (row['id'], row['session_id'])).fetchone()
                    if answer and answer[1] in {'ready', 'accepted'} and answer[2] == row.get('latest_version'):
                        row['result_summary'] = answer[0][:240] + ('…' if len(answer[0]) > 240 else '')
    messages = {'create': '确认后将按这段要求新建工作。', 'approve': '请核对具体操作和影响，再决定是否允许。',
                'inspect': f'找到 {count} 项工作。', 'summarize': f'已完成 {count} 项，其中 {with_results} 项有产物。'}
    if intent == 'inspect' and not count:
        messages[intent] = ('没有符合这次查询的工作。' if tasks else '目前还没有工作。直接告诉我想做什么，我会在这里跟进。')
        if any(t['status'] == 'completed' for t in tasks):
            messages[intent] += ' 可以到「工作成果」查看已完成的内容。'
    if topics and scope != 'all' and count:
        messages[intent] += ' 每个主题只列最近更新的一项。'
    if missing_topics:
        messages[intent] += f' 有 {missing_topics} 个主题未找到匹配工作，请补充名称或编号。'
    if intent in ACTIONS:
        messages[intent] = f'请选择要{ACTIONS[intent][0]}的工作。' if rows else '没有找到当前能这样操作的工作。请查看进度或待处理事项。'
    if intent == 'deny_tool':
        messages[intent] = ('仅拒绝所选任务的本次工具授权请求，不取消任务，也不重试。' if rows else
                            '没有找到匹配的待授权工具请求，未改变任何权限。')
    if intent in PRIORITY_ACTIONS and rows:
        messages[intent] = f'将所选任务{ACTIONS[intent][0]}。仅影响排队顺序，不打断当前操作，也不会自动启动或重试。'
    if intent == 'update' and rows:
        messages[intent] = '请选择要补充的工作。沿用原有权限，新增材料或外发需要另行核对。'
    if retry_blocker:
        messages[intent] = retry_blocker
    elif intent == 'retry' and rows:
        messages[intent] = '将按原要求重新执行一次，保留上次记录和结果。'
    if count > 8:
        messages[intent] += ' 这里只列出 8 项，优先列出点名的编号。' if mixed_limit else ' 这里只列出最近 8 项。'
    return dict(space='work', session_role='work_progress', intent=intent, prompt=text, candidates=rows,
                message=messages[intent],
                requires_confirmation=intent in ACTIONS or intent in ('create', 'approve'))


def confirmation_instruction(plan, receipt):
    label = ACTIONS[plan['intent']][0]
    suffix = f' 回执 #{receipt}' if receipt is not None else ''
    example = plan['candidates'][0]['id'] if len(plan['candidates']) == 1 else '任务编号'
    return f'尚未执行。确认请回复「确认{label} #{example}{suffix}」，任务编号换成你选的工作。'


class WorkConfirmation:
    """A preview belongs to one input channel, one conversation and one visible reply."""

    def __init__(self, store, owner, session_id):
        self.ledger = ConversationLedger(store)
        self.owner = owner
        self.session_id = session_id
        self.key = f'work:{owner}:{session_id}'

    def offer(self, plan, message_id, *, db=None, preview=None):
        rows = {str(row['id']): row.get('control_revision', row['updated_at']) for row in plan['candidates']}
        candidates = {'action': plan['intent'], 'tasks': rows, 'prompt': plan['prompt']}
        if preview and self.owner == 'local' and plan['intent'] in ACTIONS:
            candidates['confirmation'] = dict(label=ACTIONS[plan['intent']][0],
                digest=sha256(preview.encode()).hexdigest(),
                footer_length=len(confirmation_instruction(plan, message_id)) + 1)
        if self.owner == 'local' and plan['intent'] in {'inspect', 'summarize'}:
            # 同版要求可以多次失败。只固定查询时的可读原因，不保存工具原文或原始异常。
            views = []
            for row in plan['candidates']:
                view = dict(task_id=row['id'], revision=row.get('result_revision'), status=row['status'])
                if row['status'] == 'blocked' and row.get('blocker') == 'user_input_required':
                    view['needs_input'] = True
                elif row['status'] in ATTENTION and (reason := row.get('blocker_text') or work_failure_message(row.get('blocker'))):
                    view['failure_reason_text'] = reason
                views.append(view)
            candidates['views'] = views
        self.ledger.record_pending(context_id=f'{self.key}:{message_id}', owner=self.owner, conversation_id=self.session_id,
            kind='approval', candidates=candidates,
            prompt_digest=sha256(plan['prompt'].encode()).hexdigest(), expected_revision=str(message_id), db=db)

    def refine_workspace(self, origin, text, route, rows, visible):
        """目录澄清仅收窄紧邻的同类预览，不拿模型从历史带出的编号授权。"""
        if (route.operation not in ACTIONS or not route.workspace or route.workspace.strip() not in text
                or re.search(r'[#＃][0-9]', text) or route.scope not in (None, 'all')
                or (route.target.strip() and route.target.strip() != route.workspace.strip()
                    and route.target.strip() in text)):
            return route, visible
        with self.ledger.store.session() as db:
            previous = db.execute("""SELECT id,source FROM main_conversation_messages
                WHERE session_id=? AND id<? ORDER BY id DESC LIMIT 1""", (self.session_id, origin)).fetchone()
        if not previous or previous['source'] != 'reply':
            return route, visible
        receipt = previous['id']
        pending = self.ledger.peek_pending(f'{self.key}:{receipt}', expected_revision=str(receipt))
        if not pending:
            return route, visible
        proposal = json.loads(pending['candidates'])['items']
        if proposal['action'] != route.operation:
            return route, visible
        # 当前可见性、原候选版本、用户明示的目录必须同时成立。保留目录内全部
        # 候选，仍由常规预览生成新回执，绝不在澄清时消费或执行旧操作。
        eligible = {row['id'] for row in rows if row['id'] in visible
                    and str(row['id']) in proposal['tasks']
                    and proposal['tasks'][str(row['id'])] == control_revision(route.operation, row)}
        return route.model_copy(update={'target': ''}), eligible

    def claim(self, action, task, message_id, *, prompt=None, revision=None):
        pending = self.ledger.peek_pending(f'{self.key}:{message_id}', expected_revision=str(message_id))
        if pending is None:
            raise StateConflict('操作已处理或过期，请重新查看工作进度。')
        proposal = json.loads(pending['candidates'])['items']
        expected = proposal['tasks'].get(str(task))
        focus = action == 'focus' and proposal['action'] == 'inspect'
        if (not expected or (not focus and proposal['action'] != action)
                or (revision is not None and revision != expected)
                or (prompt is not None and not focus and proposal['prompt'] != prompt.strip())):
            raise StateConflict('操作和上次核对的内容不一致，请重新确认。')
        if not self.ledger.consume_pending(f'{self.key}:{message_id}', expected_revision=str(message_id)):
            raise StateConflict('这次操作已处理，请查看最新进度。')
        return proposal['prompt'], expected


class ChoiceInvalidated(StateConflict):
    """所有候选依赖的共同输入已失效，不能再重试选择。"""


class WorkChoice:
    """把补充、引用、派生的目标选择绑定到原操作，选择本身不产生新委托。"""

    def __init__(self, records, channel, owner, receipt):
        self.records = records
        self.ledger = ConversationLedger(records.store)
        self.channel, self.owner, self.receipt = channel, owner, receipt
        self.key = f'work-choice:{channel}:{owner}:{receipt}'

    @staticmethod
    def digest(value):
        return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

    @staticmethod
    def selection(records, owner, prompt):
        number = r'[#＃]([1-9][0-9]{0,17})'
        if match := re.fullmatch(rf'回执\s*{number}\s*选择任务\s*{number}[。！]?', prompt.strip()):
            return int(match[1]), int(match[2])
        if not (match := re.fullmatch(rf'(?:我选|选|选择)\s*(?:任务\s*)?{number}[。！]?', prompt.strip())):
            return None
        # 短回复仅紧接单项澄清时绑定；不能靠最近任务、未处理清单或模型猜测回执。
        with records.store.session() as db:
            row = db.execute("""SELECT o.receipt FROM work_dispatch_operations o
                WHERE o.receipt=(SELECT max(id) FROM main_conversation_messages
                    WHERE session_id=? AND source!='work_notice') AND o.status='waiting'
                  AND json_extract(o.proposal,'$.action') IN ('resume','reference','fork')
                  AND NOT EXISTS (SELECT 1 FROM work_dispatch_operations b
                      WHERE b.request_id=o.request_id AND b.receipt!=o.receipt)""", (owner,)).fetchone()
        return (row[0], int(match[1])) if row else None

    @staticmethod
    def file_identity(path):
        # 与桌面选择器核对同一组文件属性，不读正文、不为待选择项提前授权。
        try:
            info = Path(path).lstat()
        except (ValueError, OSError) as error:
            raise StateConflict('原附件已不可用，请重新选择文件。') from error
        return (path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def offer(self, proposal, candidates, artifact_boundary, message, *, reference_digest=None):
        # 不把目录、目标全文等私有内容复制进等待表。
        tasks = {str(row['id']): self.digest(row) for row in candidates}
        with self.records.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            self.records.resolve_dispatch(self.receipt, 'waiting', message, db=db)
            self.ledger.record_pending(context_id=self.key, owner=self.channel, conversation_id=self.owner,
                kind='choice', candidates={'tasks': tasks, 'artifact_boundary': artifact_boundary,
                                           'reference_digest': reference_digest},
                prompt_digest=self.digest(proposal), expected_revision=str(self.receipt),
                source_message_id=str(self.receipt), candidate_snapshot_digest=self.digest(tasks), db=db)

    def resolve(self, task_id):
        pending = self.ledger.peek_pending(self.key, expected_revision=str(self.receipt))
        if not pending:
            raise StateConflict('该选择已处理、已过期或不属于本会话，请重新核对。')
        items = json.loads(pending['candidates'])['items']
        expected = items['tasks'].get(str(task_id))
        if not expected:
            raise StateConflict('请选择原回执列出的任务，尚未执行。')
        with self.records.store.session() as db:
            row = db.execute("""SELECT o.proposal,json_extract(d.request_json,'$.previous_context.references') AS refs
                FROM work_dispatch_operations o JOIN main_conversation_messages m ON m.id=o.receipt
                LEFT JOIN conversation_decisions d ON d.request_id=o.request_id AND d.entry='desktop'
                WHERE o.receipt=? AND o.status='waiting' AND m.session_id=? AND m.source='reply'""",
                (self.receipt, self.owner)).fetchone()
        proposal = json.loads(row['proposal']) if row else None
        if (not proposal or proposal['action'] not in {'resume', 'reference', 'fork'}
                or self.digest(proposal) != pending['prompt_digest']):
            raise StateConflict('原操作已变化，请重新核对。')
        selected = next((row for row in self.records.direct_work_candidates(self.receipt)
                         if row['id'] == task_id), None)
        if not selected or self.digest(selected) != expected:
            raise StateConflict('原任务已变化或不再可见，请重新核对后再提交。')
        # 只从原委托恢复材料，不能把点击卡片时的新输入或其他分项的材料带入。
        try:
            paths = ProjectWork.operation_references(proposal, json.loads(row['refs'] or '[]'))
            if paths or items.get('reference_digest'):
                if (self.channel != 'desktop' or not paths or
                        self.digest([self.file_identity(path) for path in paths]) != items.get('reference_digest')):
                    raise StateConflict('原附件已变化或无法核对，请重新选择材料并发送。')
        except StateConflict as error:
            # 与成功派发竞争同一个一次性选择，不能覆盖已执行的回执。
            with self.records.store.session() as db:
                self.consume(db, proposal, selected)
                self.records.resolve_dispatch(self.receipt, 'rejected', '原材料已失效，未执行。', db=db)
            raise ChoiceInvalidated(str(error)) from error
        return proposal, selected, items['artifact_boundary'], paths

    def consume(self, db, proposal, selected):
        row = self.ledger.consume_pending(self.key, expected_revision=str(self.receipt), db=db)
        if (not row or row['prompt_digest'] != self.digest(proposal)
                or json.loads(row['candidates'])['items']['tasks'].get(str(selected['id'])) != self.digest(selected)
                or not db.execute("""UPDATE work_dispatch_operations SET status='proposed'
                    WHERE receipt=? AND status='waiting' AND EXISTS (SELECT 1 FROM main_conversation_messages
                    WHERE id=? AND session_id=? AND source='reply')""",
                    (self.receipt, self.receipt, self.owner)).rowcount):
            raise StateConflict('操作已处理或已过期，未重复执行。')
