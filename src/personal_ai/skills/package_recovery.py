"""从原执行记录建立独立恢复契约；不读取现有材料、不派发或发布。"""

from hashlib import sha256
import json
from pathlib import PurePosixPath
import re

from pydantic import ValidationError

from ..evaluation.read_replay import read_replay_manifest
from ..evaluation.runner import RuntimeCase
from ..persistence.database import StateConflict
from ..persistence.repositories.runtime import RuntimeStore
from ..domain.skill_repair import SKILL_REPAIR_MAX_ROUNDS


def recover_package_revision(candidates, number, sources):
    store = candidates.store
    try:
        read_replay_manifest(dict.fromkeys(sources, ''))
    except ValueError as error:
        raise StateConflict(str(error)) from error
    request = json.dumps(sources, ensure_ascii=False, sort_keys=True)
    with store.session() as db:
        db.execute('BEGIN IMMEDIATE')
        saved = db.execute('SELECT * FROM skill_package_recoveries WHERE original=?', (number,)).fetchone()
        if saved:
            if saved['request'] != request:
                raise StateConflict('原修订已恢复，不能更换历史证据；请查询原回执')
            return {'original': number, 'recovered': saved['recovered'], 'created_at': saved['created_at']}
        row, inputs, _ = candidates._baseline(db, number)
        cycle = candidates.revision_cycle(number, db=db)
        if db.execute('''SELECT 1 FROM skill_package_recoveries r
                JOIN skill_package_revision_lineage l ON l.candidate=r.recovered WHERE l.root=?''', (cycle['root'],)).fetchone():
            raise StateConflict('同一周期已建立历史恢复契约，不能反复重建')
        if cycle['candidate_rounds_used'] >= SKILL_REPAIR_MAX_ROUNDS:
            raise StateConflict('同一周期三轮候选已耗尽，不能借恢复重置')
        if db.execute('SELECT 1 FROM skill_package_releases WHERE candidate=?', (number,)).fetchone():
            raise StateConflict('已发布修订不能通过历史材料恢复重建')
        if db.execute('SELECT 1 FROM skill_package_replay_materials WHERE candidate=?', (number,)).fetchone():
            raise StateConflict('已有冻结材料，不能替换为事后历史恢复材料')
        if db.execute('''SELECT 1 FROM skill_package_candidate_calls c JOIN skill_package_revision_lineage l
                ON l.candidate=c.candidate WHERE l.root=? AND c.response IS NULL''', (cycle['root'],)).fetchone():
            raise StateConflict('原调用结果未知，须先核对；不能通过恢复重放')
        conditions = inputs.get('replay_conditions')
        if conditions is None or sha256(json.dumps(conditions, ensure_ascii=False, sort_keys=True).encode()).hexdigest() != inputs['replay_conditions_digest']:
            raise StateConflict('原修订缺少完整且有效的冻结复跑条件')
        scope = conditions['tool_scope']
        if scope.get('skill_scripts', False) or set(scope['capabilities']) != {'document.read'}:
            raise StateConflict('历史恢复仅支持原授权的只读材料任务')
        origin = inputs['origin']
        artifact = db.execute('SELECT created_at FROM runtime_artifacts WHERE id=? AND task_id=? AND session_id=?',
                              (inputs['artifact_id'], origin['task_id'], origin['session_id'])).fetchone()
        files, evidence, paths = {}, [], set()
        if not 1 <= len(sources) <= 8:
            raise StateConflict('须指定 1 至 8 条完整历史读取')
        for name, source in sources.items():
            path = PurePosixPath(source['path'])
            if (not path.is_absolute() or str(path) != source['path'] or '..' in path.parts
                    or path.name == '.env' or path.name.startswith('.env.') or source['path'] in paths
                    or not (str(path) in (scope['read_files'] or ()) or
                            any(path.is_relative_to(root) for root in scope['read_roots']))):
                raise StateConflict('材料路径不在原冻结范围内，或重复/非规范')
            paths.add(str(path))
            message = db.execute('SELECT * FROM runtime_messages WHERE id=?', (source['message_id'],)).fetchone()
            if message is None or message['session_id'] != origin['session_id'] or message['role'] != 'tool' or message['name'] != 'read':
                raise StateConflict('历史消息必须是原会话的 read 工具结果')
            call = db.execute('SELECT * FROM runtime_tool_calls WHERE session_id=? AND call_id=?',
                              (origin['session_id'], message['tool_call_id'])).fetchone()
            if (call is None or call['task_id'] != origin['task_id'] or call['tool'] != 'read' or call['status'] != 'ok'
                    or call['finished_at'] != message['created_at'] or artifact is None
                    or message['created_at'] > artifact['created_at']
                    or json.loads(call['argument_keys']) != ['path']
                    or call['arguments_digest'] != RuntimeStore.arguments_digest({'path': str(path)})):
                raise StateConflict('历史读取的来源、完整参数或成功状态无法核验；不拼接分段读取')
            try:
                result = json.loads(message['content'])
            except json.JSONDecodeError as error:
                raise StateConflict('历史读取结果格式无法核验') from error
            if not isinstance(result, dict) or result.get('status') != 'ok' or not isinstance(result.get('summary'), str):
                raise StateConflict('历史读取不是成功文本结果')
            text = result['summary']
            if ('工具结果已截断' in text or re.search(r'\[(?:Showing lines |Line \d+ is |\d+ more lines in file\.)', text)
                    or sha256(text.encode()).hexdigest() != source['sha256']):
                raise StateConflict('历史正文已截断或与指定完整正文摘要不一致')
            files[name] = text
            evidence.append({'name': name, 'message_id': message['id'], 'tool_record_id': call['id'],
                             'call_id': call['call_id'], 'path': str(path), 'sha256': source['sha256'],
                             'read_at': message['created_at']})
        try:
            RuntimeCase(name='历史读取恢复', packet=conditions['goal'], read_files=files)
        except ValidationError as error:
            raise StateConflict('历史材料超出既有回放限制，不截断原文') from error
        original_control = db.execute('SELECT * FROM skill_package_revision_controls WHERE candidate=?', (number,)).fetchone()
        inputs = dict(inputs, validation_plan=None, plan_execution_limit=1, revision_guidance_version=2,
                      coverage_review_enabled=True)
        recovered = db.execute('INSERT INTO skill_package_candidates(request_digest,parent,inputs) VALUES (?,?,?)',
            (sha256(('historical-read-recovery\n' + str(number) + '\n' + request).encode()).hexdigest(),
             row['parent'], json.dumps(inputs, ensure_ascii=False, sort_keys=True))).lastrowid
        db.execute('INSERT INTO skill_package_revision_lineage(candidate,root,previous) VALUES (?,?,?)',
                   (recovered, cycle['root'], number))
        db.execute('UPDATE skill_package_revision_lineage SET superseded_by=? WHERE candidate=?', (recovered, number))
        db.execute("""UPDATE skill_package_revision_controls SET state='superseded',authorized=0,
            epoch=epoch+1,error='historical_evidence_recovery' WHERE candidate=?""", (number,))
        digest = sha256(json.dumps(read_replay_manifest(files), sort_keys=True).encode()).hexdigest()
        material_request = {name: {'path': source['path'], 'sha256': source['sha256']} for name, source in sources.items()}
        db.execute('INSERT INTO skill_package_replay_materials VALUES (?,?,?,?)',
                   (recovered, json.dumps(material_request, ensure_ascii=False, sort_keys=True), json.dumps(files, ensure_ascii=False), digest))
        result = db.execute('''INSERT INTO skill_package_recoveries(original,recovered,request,evidence)
            VALUES (?,?,?,?) RETURNING original,recovered,created_at''',
            (number, recovered, request, json.dumps({'reads': evidence, 'original_execution': dict(original_control) if original_control else None}, ensure_ascii=False))).fetchone()
        return dict(result)
