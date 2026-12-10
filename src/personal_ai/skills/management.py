"""管理 Skill 的受控执行器：模型只提交已授权请求编号，不选择路径或类别。"""

import asyncio
from contextlib import nullcontext
import json
from uuid import uuid4

from ..capabilities.registry import PiToolBinding
from ..domain.calls import ToolResult
from ..persistence.database import StateConflict


MANAGEMENT_TOOL = PiToolBinding(
    'skill_manage', 'skill.manage', 'write_local', 'state', 'task_authorization',
    adapter='harness', description='执行当前任务已授权的 Skill 管理请求；只接受请求编号，不接受新参数。',
    input_schema={'type': 'object', 'properties': {'request_id': {'type': 'string'}},
                  'required': ['request_id'], 'additionalProperties': False},
)


PROPOSAL_TOOL = PiToolBinding(
    'skill_propose', 'skill.propose', 'analyze', 'state', 'automatic_if_authorized',
    adapter='harness', description='提交待用户确认的 Skill 管理提案；只保存参数，不安装、不授予执行权限。',
    input_schema={'type': 'object', 'properties': {
        'operation': {'type': 'string'},
        'arguments': {'type': 'object', 'additionalProperties': True}},
        'required': ['operation', 'arguments'], 'additionalProperties': False},
)


class SkillManagement:
    def __init__(self, library):
        self.library = library
        with library.store.session() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS skill_management_requests (
                id TEXT PRIMARY KEY, task_id INTEGER NOT NULL,
                operation TEXT NOT NULL, arguments TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'authorized', result TEXT, error TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )''')

    @staticmethod
    def validate(operation, arguments):
        required, optional = {
            'install_github': ({'repository', 'skill'}, {'ref', 'alias'}),
            'inspect_github': ({'repository'}, {'ref'}),
            'install_local': ({'directory'}, {'personal', 'alias', 'rules_path'}),
            'list': (set(), {'include_removed'}),
            'detail': ({'version'}, set()),
            'bindings': ({'project_key'}, set()),
            'bind': ({'project_key', 'version'}, {'expected_version'}),
            'unbind': ({'project_key', 'version'}, set()),
            'rollback_binding': ({'project_key', 'version', 'expected_version'}, set()),
            'uninstall': ({'version'}, set()),
            'restore': ({'version'}, set()),
            'fork_personal': ({'version', 'alias'}, set()),
            'attach_acceptance_rules': ({'version', 'path'}, set()),
        }.get(operation, (None, None))
        if required is None or not isinstance(arguments, dict) or not required <= arguments.keys() or arguments.keys() - required - optional:
            raise StateConflict('不支持的管理操作或参数')
        if operation in {'install_github', 'inspect_github'}:
            from .github import repository_name
            repository = arguments['repository']
            if not isinstance(repository, str) or len(repository) > 250:
                raise StateConflict('请指定公开 GitHub 仓库')
            repository_name(repository)
        for key, value in arguments.items():
            if key in {'personal', 'include_removed'}:
                if type(value) is not bool:
                    raise StateConflict('管理开关参数必须为布尔值')
            elif key in {'alias', 'expected_version'} and value is None and not (key == 'alias' and operation == 'fork_personal'):
                continue
            elif not isinstance(value, str) or not value.strip():
                raise StateConflict('管理参数必须为非空字符串')

    def is_installer(self, version):
        if version is None:
            return False
        item = self.library.require_available(version)
        return item['category'] == 'builtin' and item['alias'] == 'skill-installer'

    def propose(self, task_id, operation, arguments):
        self.validate(operation, arguments)
        serialized = json.dumps(arguments, ensure_ascii=False, sort_keys=True)
        with self.library.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            # 旧请求参数未统一排序，用解析值比较，保留历史请求的去重语义。
            existing = next((row for row in db.execute(
                'SELECT id,arguments,status FROM skill_management_requests WHERE task_id=? AND operation=? ORDER BY rowid',
                (task_id, operation)) if json.loads(row['arguments']) == arguments
                and (operation not in {'list', 'detail', 'bindings'} or row['status'] in {'proposed', 'authorized', 'running'})), None)
            if existing:
                return existing['id']
            number = uuid4().hex
            db.execute("INSERT INTO skill_management_requests(id,task_id,operation,arguments,status) VALUES (?,?,?,?,'proposed')",
                       (number, task_id, operation, serialized))
            return number

    def authorize(self, task_id, operation, arguments, *, db=None, proposal_id=None):
        # 模型只能登记提案；只有正式用户入口能将其变为可执行请求。
        self.validate(operation, arguments)
        with (self.library.store.session() if db is None else nullcontext(db)) as db:
            if not db.in_transaction:
                db.execute('BEGIN IMMEDIATE')
            if proposal_id is not None:
                row = db.execute('SELECT * FROM skill_management_requests WHERE id=? AND task_id=?',
                                 (proposal_id, task_id)).fetchone()
                if row is None or row['operation'] != operation or json.loads(row['arguments']) != arguments:
                    raise StateConflict('提案已变化或不属于当前任务，请重新核对')
            else:
                row = next((item for item in db.execute(
                    'SELECT * FROM skill_management_requests WHERE task_id=? AND operation=? ORDER BY rowid',
                    (task_id, operation)) if json.loads(item['arguments']) == arguments
                    and (operation not in {'list', 'detail', 'bindings'} or item['status'] in {'proposed', 'authorized', 'running'})), None)
            if row is not None:
                if row['status'] not in {'proposed', 'authorized'}:
                    raise StateConflict('相同管理请求已经派发，请查询原请求结果，不重复授权')
                db.execute("UPDATE skill_management_requests SET status='authorized' WHERE id=?", (row['id'],))
                return row['id']
            number = uuid4().hex
            db.execute('INSERT INTO skill_management_requests(id,task_id,operation,arguments) VALUES (?,?,?,?)',
                       (number, task_id, operation, json.dumps(arguments, ensure_ascii=False, sort_keys=True)))
            return number

    def requests(self, task_id):
        with self.library.store.session() as db:
            return [self.status(task_id, row['id']) for row in db.execute(
                'SELECT id FROM skill_management_requests WHERE task_id=? ORDER BY rowid', (task_id,))]

    def status(self, task_id, request_id):
        with self.library.store.session() as db:
            row = db.execute('SELECT * FROM skill_management_requests WHERE id=? AND task_id=?',
                             (request_id, task_id)).fetchone()
        if row is None:
            raise StateConflict('管理请求不属于当前任务')
        item = dict(row)
        item['arguments'] = json.loads(item['arguments'])
        item['result'] = json.loads(item['result']) if item['result'] else None
        return item

    async def execute(self, task_id, request_id):
        with self.library.store.session() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM skill_management_requests WHERE id=? AND task_id=?',
                             (request_id, task_id)).fetchone()
            if row is None:
                raise StateConflict('管理请求不属于当前任务')
            if row['status'] == 'succeeded':
                return json.loads(row['result'])
            if row['status'] != 'authorized':
                raise StateConflict('该管理请求已派发或结果未确认，请查询原请求，不重复执行')
            arguments = json.loads(row['arguments'])
            # 已授权的历史请求也必须符合当前可执行操作范围。
            self.validate(row['operation'], arguments)
            db.execute("UPDATE skill_management_requests SET status='running' WHERE id=?", (request_id,))
        operation = getattr(self.library, row['operation'])
        def perform():
            try:
                result = operation(**arguments)
            except (StateConflict, KeyError) as error:
                with self.library.store.session() as db:
                    db.execute("UPDATE skill_management_requests SET status='failed',error=? WHERE id=?", (str(error), request_id))
                raise
            # 结果与实际工作在同一线程保存；等待方取消不丢失已完成结果。
            with self.library.store.session() as db:
                db.execute("UPDATE skill_management_requests SET status='succeeded',result=? WHERE id=?",
                           (json.dumps(result, ensure_ascii=False), request_id))
            return result
        return await asyncio.to_thread(perform)

    def gateway(self, task_id, fallback=None):
        management = self
        class Gateway:
            async def execute(self, call, binding):
                if binding == PROPOSAL_TOOL:
                    try:
                        number = management.propose(task_id, **call.arguments)
                    except StateConflict as error:
                        return ToolResult('failed', str(error))
                    item = management.status(task_id, number)
                    message = ('仅保存提案，等待用户通过 /skill-manage approve 确认；尚未安装。'
                               if item['status'] == 'proposed' else
                               '相同请求已存在，沿用原编号和状态；不要重复授权或执行，先通过 /skill-manage status 查询原结果。')
                    return ToolResult('ok', json.dumps({'proposal_id': number, 'status': item['status'],
                        'message': message}, ensure_ascii=False))
                if binding != MANAGEMENT_TOOL and fallback is not None:
                    return await fallback.execute(call, binding)
                if binding != MANAGEMENT_TOOL or set(call.arguments) != {'request_id'}:
                    raise StateConflict('管理工具参数未获授权')
                try:
                    result = await management.execute(task_id, call.arguments['request_id'])
                except StateConflict as error:
                    return ToolResult('failed', str(error))
                return ToolResult('ok', json.dumps(result, ensure_ascii=False))
        return Gateway()
