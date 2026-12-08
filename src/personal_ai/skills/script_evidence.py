"""冻结原任务已保存的脚本证据引用，不从宿主磁盘补造条件。"""

from hashlib import sha256
import json
from pathlib import PurePosixPath

from ..persistence.database import StateConflict


def _digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _descriptor(row, *, include_inputs=True, include_status=True):
    environment = json.loads(row['environment']) if row['environment'] is not None else None
    workspace = None
    if row['manifest'] is not None:
        workspace = {'manifest': json.loads(row['manifest']), 'sha256': row['sha256'], 'failure': row['failure']}
        raw = row['content']
        if (sha256(raw).hexdigest() if raw is not None else None) != row['sha256']:
            raise StateConflict('原脚本工作目录快照摘要不匹配')
    result = {'tool_record_id': row['id'], 'call_id': row['call_id'],
            'arguments_digest': row['arguments_digest'], 'created_at': row['created_at'],
            'environment_digest': _digest(environment) if environment is not None else None,
            'workspace_digest': _digest(workspace) if workspace is not None else None}
    if include_status:
        result['status'] = row['status']
        if row['status'] == 'cancelled' and row['reason'] == 'tool_dispatch_interrupted':
            result['reason'] = row['reason']
    if include_inputs:
        inputs = None
        if row['input_manifest'] is not None:
            raw = row['input_content']
            if (sha256(raw).hexdigest() if raw is not None else None) != row['input_sha256']:
                raise StateConflict('原脚本输入快照摘要不匹配')
            inputs = {'manifest': json.loads(row['input_manifest']), 'sha256': row['input_sha256'],
                      'failure': row['input_failure']}
        result['inputs_digest'] = _digest(inputs) if inputs is not None else None
    return result


def _rows(db, task_id, session_id, cutoff):
    return db.execute('''SELECT t.id,t.call_id,t.arguments_digest,t.created_at,t.status,t.reason,e.environment,
        w.manifest,w.content,w.sha256,w.failure,
        i.manifest AS input_manifest,i.content AS input_content,i.sha256 AS input_sha256,i.failure AS input_failure
        FROM runtime_tool_calls t
        LEFT JOIN runtime_script_environments e ON e.tool_record_id=t.id
        LEFT JOIN runtime_script_workspaces w ON w.tool_record_id=t.id
        LEFT JOIN runtime_script_inputs i ON i.tool_record_id=t.id
        WHERE t.task_id=? AND t.session_id=? AND t.tool='bash' AND t.created_at<=? ORDER BY t.id''',
        (task_id, session_id, cutoff)).fetchall()


def _context_boundary(db, origin, message_id):
    row = db.execute("""SELECT id,role,content,input_text,created_at FROM runtime_messages
        WHERE id=? AND session_id=? AND role IN ('user','confirmation')""",
        (message_id, origin['session_id'])).fetchone()
    if row is None:
        raise StateConflict('原脚本回放的对话边界缺失')
    return {'message_id': row['id'], 'created_at': row['created_at'], 'digest': _digest(dict(row))}


def _read_records(db, origin, boundary, cutoff):
    return db.execute("""SELECT t.id,t.status,t.arguments_digest,t.created_at,m.id AS message_id,m.content
        FROM runtime_tool_calls t LEFT JOIN runtime_messages m
        ON m.session_id=t.session_id AND m.tool_call_id=t.call_id AND m.role='tool' AND m.created_at<=?
        AND m.name='read' AND m.created_at=t.finished_at
        WHERE t.task_id=? AND t.session_id=? AND t.tool='read' AND t.created_at>=? AND t.created_at<=?
        AND t.status NOT IN ('proposed','denied')
        AND NOT (t.status='cancelled' AND t.reason IS 'tool_dispatch_interrupted') ORDER BY t.id,m.id""",
        (cutoff, origin['task_id'], origin['session_id'], boundary['created_at'], cutoff)).fetchall()


def _read_reference(row):
    data = dict(row)
    del data['created_at']
    return {'tool_record_id': row['id'], 'digest': _digest(data)}


def _delivery_records(db, origin, cutoff):
    return [dict(row) for row in db.execute("""SELECT t.id,t.status,t.created_at,t.finished_at,
        s.artifact_id,s.delivery_root,s.manifest,s.sha256 FROM runtime_tool_calls t
        LEFT JOIN runtime_script_snapshots s ON s.tool_record_id=t.id
        WHERE t.task_id=? AND t.session_id=? AND t.tool='bash' AND t.created_at<=?
        AND t.status NOT IN ('proposed','denied')
        AND NOT (t.status='cancelled' AND t.reason IS 'tool_dispatch_interrupted') ORDER BY t.id""",
        (origin['task_id'], origin['session_id'], cutoff))]


def _possibly_dispatched(call):
    status = call.get('status')
    if status in {'denied', 'proposed'}:
        return False
    return not (status == 'cancelled' and call.get('reason') == 'tool_dispatch_interrupted')


def freeze_script_evidence(db, artifact, *, boundary_message_id=None):
    result = {'cutoff': artifact['created_at'], 'calls': [_descriptor(row) for row in _rows(
        db, artifact['task_id'], artifact['session_id'], artifact['created_at'])]}
    if boundary_message_id is not None:
        boundary = _context_boundary(db, artifact, boundary_message_id)
        result['context_boundary'] = boundary
        reads = _read_records(db, artifact, boundary, result['cutoff'])
        result['reads'] = [_read_reference(row) for row in reads]
        if reads:
            result['read_deliveries'] = _digest(_delivery_records(db, artifact, result['cutoff']))
            result['read_timeline'] = _digest([(row['id'], row['created_at']) for row in reads])
        result['start_tool_record_id'] = next((call['tool_record_id'] for call in result['calls']
            if call['created_at'] >= boundary['created_at'] and _possibly_dispatched(call)), None)
    return result


def read_script_evidence(db, origin, frozen):
    # 只取冻结ID；之后的调用不并入同一修订，已有记录漂移则拒绝。
    rows = {row['id']: row for row in _rows(db, origin['task_id'], origin['session_id'], frozen['cutoff'])}
    boundary = frozen.get('context_boundary')
    if boundary is not None and _context_boundary(db, origin, boundary['message_id']) != boundary:
        raise StateConflict('冻结的原脚本对话边界已变化')
    result = []
    for expected in frozen['calls']:
        row = rows.get(expected['tool_record_id'])
        if row is None or _descriptor(row, include_inputs='inputs_digest' in expected, include_status='status' in expected) != expected:
            raise StateConflict('冻结的原脚本执行证据缺失或已变化')
        environment = json.loads(row['environment']) if row['environment'] is not None else None
        workspace = None if row['manifest'] is None else {
            'manifest': json.loads(row['manifest']), 'content': row['content'],
            'sha256': row['sha256'], 'failure': row['failure']}
        inputs = None
        if 'inputs_digest' in expected and row['input_manifest'] is not None:
            inputs = {'manifest': json.loads(row['input_manifest']), 'content': row['input_content'],
                      'sha256': row['input_sha256'], 'failure': row['input_failure']}
        item = expected | {'environment': environment, 'initial_workspace': workspace, 'inputs': inputs}
        if boundary is not None:
            item['is_replay_start'] = expected['tool_record_id'] == frozen['start_tool_record_id']
        result.append(item)
    return result


def script_replay_options(evidence):
    """仅从已经核验的原调用记录构造回放条件，不访问原材料路径。"""
    from ..evaluation.script_inputs import frozen_script_inputs
    from ..evaluation.script_workspace import script_workspace_members

    starts = [index for index, item in enumerate(evidence) if item.get('is_replay_start')]
    if len(starts) != 1:
        raise StateConflict('原脚本证据缺少唯一的用户输入边界起点，不能猜测回放状态')
    start = evidence[starts[0]]
    calls = [item for item in evidence[starts[0]:] if _possibly_dispatched(item)]
    if start.get('status') not in {'ok', 'failed'} or any(item.get('status') not in {'ok', 'failed'} for item in calls):
        raise StateConflict('原脚本调用存在未确认结果，不能自动重放')
    environment, inputs = start['environment'], start['inputs']
    if not environment or not environment.get('script_runtime') or inputs is None:
        raise StateConflict('原脚本运行环境或输入快照缺失，不能用当前宿主条件补造')
    if any(item['environment'] != environment for item in calls):
        raise StateConflict('原任务期间脚本环境发生变化，不能用单一环境代替')
    if any(item['inputs'] != inputs for item in calls):
        raise StateConflict('原任务期间外部输入发生变化，不能用单份快照代替')
    try:
        paths = {item['path']: f'inputs/{index:04d}/{PurePosixPath(item["path"]).name}'
                 for index, item in enumerate(inputs['manifest'], 1)}
        frozen_script_inputs(inputs, paths)
        script_workspace_members(start['initial_workspace'])
    except (KeyError, TypeError, ValueError) as error:
        raise StateConflict('原脚本输入或初始工作区归档不完整，不能启动回放') from error
    return {'script_environment': environment, 'initial_workspace': start['initial_workspace'],
            'input_snapshot': inputs, 'input_paths': paths}



def verify_script_reads(db, origin, frozen, options, resource_files):
    from ..evaluation.script_inputs import frozen_script_inputs
    from ..persistence.repositories.runtime import RuntimeStore

    records = _read_records(db, origin, frozen['context_boundary'], frozen['cutoff'])
    references = frozen.get('reads')
    if references is None and records:
        raise StateConflict('旧修订缺少冻结的原 read 记录')
    if references is not None and [_read_reference(row) for row in records] != references:
        raise StateConflict('冻结的原 read 记录已变化')
    if not records:
        return
    deliveries = _delivery_records(db, origin, frozen['cutoff']) if 'read_deliveries' in frozen else []
    if 'read_deliveries' in frozen and (_digest(deliveries) != frozen['read_deliveries']
            or _digest([(row['id'], row['created_at']) for row in records]) != frozen.get('read_timeline')):
        raise StateConflict('原 read 与脚本交付快照的时间线或身份已变化')
    restored = frozen_script_inputs(options['input_snapshot'], options['input_paths'])
    files = {**resource_files, **{source: restored[target] for source, target in options['input_paths'].items()}}
    by_arguments = {RuntimeStore.arguments_digest({'path': path}): content
                    for path, content in files.items()}
    seen = set()
    for row in records:
        if row['id'] in seen or row['status'] != 'ok' or row['message_id'] is None:
            raise StateConflict(f'原 read 记录 {row["id"]} 缺少唯一、成功的返回结果')
        seen.add(row['id'])
        try:
            original = json.loads(row['content'])
        except json.JSONDecodeError as error:
            raise StateConflict(f'原 read 记录 {row["id"]} 的保存结果不是合法 JSON') from error
        if not isinstance(original, dict) or original.get('status') != 'ok' or not isinstance(original.get('summary'), str):
            raise StateConflict(f'原 read 记录 {row["id"]} 的保存结果格式不受支持')
        expected = by_arguments.get(row['arguments_digest'])
        if expected is None:
            delivery = next((item for item in reversed(deliveries) if item['id'] < row['id']), None)
            expected = _read_delivery_member(db, delivery, row)
        if expected is None:
            raise StateConflict(f'原 read 记录 {row["id"]} 的参数未匹配冻结材料、Skill 资源或已完成的交付快照')
        if original['summary'].encode() != expected:
            raise StateConflict(f'原 read 记录 {row["id"]} 的结果与冻结全文不一致')


def _read_delivery_member(db, delivery, read):
    from ..evaluation.script_workspace import script_workspace_members
    from ..persistence.repositories.runtime import RuntimeStore

    if (delivery is None or delivery['status'] != 'ok' or not delivery['finished_at']
            or delivery['finished_at'] > read['created_at'] or not delivery['delivery_root']):
        return None
    root = PurePosixPath(delivery['delivery_root'])
    if not root.is_absolute() or '..' in root.parts:
        raise StateConflict('原脚本交付路径无效')
    row = db.execute('SELECT content FROM runtime_script_snapshots WHERE artifact_id=?',
                     (delivery['artifact_id'],)).fetchone()
    if row is None:
        raise StateConflict('原脚本交付归档缺失')
    try:
        members = script_workspace_members({'content': row['content'], 'sha256': delivery['sha256'],
                                            'manifest': json.loads(delivery['manifest']), 'failure': None})
    except (TypeError, ValueError) as error:
        raise StateConflict('原脚本交付归档无效') from error
    return next((content for path, directory, content in members if not directory and
                 RuntimeStore.arguments_digest({'path': str(root / path)}) == read['arguments_digest']), None)
