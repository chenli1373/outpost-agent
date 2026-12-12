"""接管和继续逐轮复验时沿用相同的材料、权限和预算检查。"""

from contextlib import nullcontext
from hashlib import sha256
import json
from pathlib import Path

from ..capabilities import ToolRegistry
from ..domain.calls import ToolCall
from ..domain.session import directory_reference_preview
from ..persistence.database import StateConflict
from .runtime_service import RuntimeHandle, RuntimeService


def check_replay_constraints(store, runtime_service, trigger, *, db=None, input_turn=None, followups=()):
    task_id = trigger['task_id']
    with (store.session() if db is None else nullcontext(db)) as db:
        permission = None
        if runtime_service.permission_factory:
            permission = runtime_service.runtime.permission_broker(task_id, db=db)
            state = permission.effective_state
            if state not in {'declared', 'authorized'}:
                issue = {'expired': '已过期', 'revoked': '已撤回'}.get(state, '无效')
                raise StateConflict(f'原始 Runtime 任务授权{issue}，请核对原任务授权后再复验')
        attempts = trigger['evidence'].get('attempt_ids', [])
        writes = store.runtime_replay_writes(db, task_id, attempts[-1]) if attempts else []
        if not followups:
            writes = [row for row in writes if row['status'] in {'new_file', 'edit'}]
        if followups or writes:
            allowed = {'document.read'} | {f"artifact.{row['tool']}" for row in writes if 'tool' in row}
            if writes and (permission is None or not runtime_service.policy_factory):
                raise StateConflict('逐轮隔离写入需要任务授权和工具审查')
            if permission is not None and (permission.capabilities - allowed or permission.skill_scripts):
                raise StateConflict('普通追问逐轮复验需要有效的只读权限范围' if not writes
                                    else '逐轮隔离写入仅支持原任务中使用的文件授权')
            if followups and len(followups[-1]) == 5 and (permission is None or permission.effective_state != 'authorized'
                                          or not permission.capabilities):
                raise StateConflict('包含撤权的逐轮复验需要有效的只读授权' if not writes
                                    else '包含撤权的逐轮复验需要有效的文件授权')
        if not attempts or not isinstance(runtime_service, RuntimeService):
            return
        directories = list(store.runtime_repair_initial_directories(db, task_id, attempts[-1])) if input_turn in (None, 1) else []
        for turn in followups[max(0, (input_turn or 1) - 2):]:
            if len(turn) >= 3:
                directories.extend(turn[2])
        for directory, preview in directories:
            path = Path(directory)
            if (permission is None or permission.effective_state != 'authorized'
                    or 'document.read' not in permission.capabilities
                    or not any(path.is_relative_to(root) for root in permission.read_roots)):
                raise StateConflict('当前授权不覆盖原目录预览，请核对材料授权范围')
            try:
                resolved = path.resolve(strict=True)
                current_preview = directory_reference_preview(path) if resolved == path else None
            except (OSError, ValueError, RuntimeError) as error:
                raise StateConflict('原目录无法核对，请检查原材料') from error
            if current_preview != preview:
                raise StateConflict('原目录预览已变化，无法复验')
        reads = store.runtime_repair_original_reads(db, task_id, attempts[-1])
        first_mutations = {}
        for row in sorted(writes, key=lambda row: row['input_turn']):
            if row['status'] in {'new_file', 'edit'}:
                first_mutations.setdefault(row['path'], row)
        if input_turn is not None:
            reads = [row for row in reads if row['input_turn'] >= input_turn]
            writes = [row for row in writes if row['input_turn'] >= input_turn]
        for row in writes:
            if (row['status'] not in {'new_file', 'edit'} or permission is None or not permission.review(
                    ToolCall(str(row['id']), row['tool'], {'path': row['path']}),
                    ToolRegistry().get(row['tool'])).allowed):
                raise StateConflict(f'当前授权或证据无法复验原写入记录 {row["id"]}')
        if reads and permission is not None:
            binding = ToolRegistry().get('read')
            for row in reads:
                call = ToolCall(str(row['id']), 'read', {'path': row['path']})
                mutation = first_mutations.get(row['path'])
                frozen_read = mutation is not None and (
                    mutation['input_turn'] < row['input_turn']
                    or (mutation['input_turn'] == row['input_turn'] and store.replay_mutation_read_matches(row, mutation))
                    or (mutation['input_turn'] > row['input_turn'] and mutation.get('before_sha256') == row['sha256']))
                if not permission.review(call, binding, replay_output=frozen_read).allowed:
                    raise StateConflict(f'当前授权无法读取原材料，请核对原读取记录 {row["id"]} 和任务授权范围')
        required = len({(row['input_turn'] if input_turn is not None else None, row['path'], row['sha256'])
                        for row in reads})
        store.check_runtime_repair_read_budget(db, task_id, required + len(writes), call_cap=runtime_service.max_tool_calls,
                                               proposal_cap=runtime_service.max_tool_proposals)


def check_replay_budget(runtime_service, db, task_id, required, *, session_id=None):
    task = db.execute('SELECT model_call_limit FROM runtime_tasks WHERE id=?', (task_id,)).fetchone()
    limit = task['model_call_limit'] if task['model_call_limit'] is not None else runtime_service.max_turns
    used = runtime_service.runtime.model_call_progress(session_id, db=db)[0] if session_id is not None else 0
    if limit is not None and used + required > limit:
        raise StateConflict('原任务复验模型额度不足，无法完成所有已记录的输入轮次')


def paused_replay(store, service, task_id):
    if not isinstance(service, RuntimeService) or service.runtime.task(task_id)['status'] != 'paused':
        return None
    with store.session() as db:
        for repair in store.list_repairs(runtime_task_id=task_id):
            if repair['status'] != 'cli_replay_running':
                continue
            detail = store.get_repair(repair['id'])
            started = detail['history'][-1]
            if not started.get('initial_pause'):
                continue
            attempt_id = started['replay_attempt_id']
            session = store.runtime_replay_waiting_for_resume(db, task_id, attempt_id)
            if session:
                return detail, RuntimeHandle(task_id, session['id'], attempt_id)
    return None


def replay_followups(store, service, detail, *, resuming):
    started = detail['history'][-1]
    turns = started.get('expected_turns') or 0
    if not turns or (turns == 1 and not resuming):
        return ()
    task_id = detail['trigger']['task_id']
    origin = detail['trigger']['evidence']['attempt_ids'][-1]
    with store.session() as db:
        if resuming:
            check_replay_budget(service, db, task_id, turns)
        followups = store.check_runtime_repair_replay_turns(task_id, attempt_id=origin, db=db)
    if len(followups) + 1 != turns or (
            turns > 1 and sha256(json.dumps(followups).encode()).hexdigest() != started['followups_digest']):
        action = '继续' if resuming else '接管'
        raise StateConflict(f'原任务追问已变化，无法{action}逐轮复验')
    return followups
