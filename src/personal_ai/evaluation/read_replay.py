from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from ..artifacts.file_evidence import capture_verified_file
from ..artifacts.script_environment import ScriptEnvironmentCache
from ..runtime.context import ContextLimit
from ..runtime.hooks import RuntimeHooks
from ..runtime.script_environment import RuntimeScriptEnvironments
from ..runtime.skill_invocation import REPLAY_INVOCATION_FILE
from ..adapters.pi.model import runtime_prompt
from ..application.agent_execution import AgentExecutionService, IsolatedReplay
from ..adapters.pi.runner import PI_CALL_TIMEOUT, PiRunner, WorkerError, WorkerResult
from ..capabilities.mcp import McpError
from ..capabilities.registry import PI_TOOL_BINDINGS, ToolRegistry
from ..domain.session import Message
from ..domain.calls import ModelDispatchBlocked, ModelProviderError, ModelTimeout, is_completed_read_error
from ..persistence.database import StateConflict, Store
from ..persistence.repositories.runtime import RuntimeStore
from ..policy.permissions import PermissionBroker, ToolDecision
from ..policy.tool_review import PolicyReview, RUNTIME_SHELL_COMMANDS
from ..skills.model_invocation import SkillInvocation

from .mcp_replay import open_mcp_replay
from .environment import replay_environment
from .script_workspace import restore_script_workspace
from .script_inputs import frozen_script_inputs


def check_script_replay_environment(expected, **usage):
    digest = sha256(json.dumps(expected.get('manifest'), sort_keys=True).encode()).hexdigest()
    try:
        current = replay_environment()
    except StateConflict as error:
        raise WorkerError('无法核对脚本回放执行环境', reason='replay_environment_unavailable', **usage) from error
    if digest != expected.get('digest') or current['digest'] != digest:
        raise WorkerError('脚本回放执行环境与冻结条件不一致', reason='replay_environment_changed', **usage)
    if not expected.get('script_runtime'):
        raise WorkerError('原调用没有冻结脚本运行环境，不能以当前宿主环境代替',
                          reason='replay_script_environment_unavailable', **usage)


READ_LIMIT = 8
PROPOSAL_LIMIT = 16


def read_replay_manifest(files):
    paths = [PurePosixPath(name) for name in files]
    if any(not path.parts or path.is_absolute() or '..' in path.parts or str(path) != name
           or '\\' in name or any(ord(char) < 32 for char in name)
           for name, path in zip(files, paths)) or any(
               other in path.parents for path in paths for other in paths):
        raise ValueError('回放文件需要使用互不冲突的规范相对路径')
    return {name: sha256(text if isinstance(text, bytes) else text.encode()).hexdigest() for name, text in sorted(files.items())}


class ReplayFilePolicy(PolicyReview):
    def __init__(self, workspace, writable_files, snapshot_files, *, shell=False):
        super().__init__(allowed_roots=(workspace,), writable_roots=(workspace,),
                         allowed_commands=RUNTIME_SHELL_COMMANDS if shell else frozenset())
        self.writable_files = frozenset(workspace / name for name in writable_files)
        self.readable_files = self.writable_files | {workspace / name for name in snapshot_files}

    def _read(self, arguments):
        path = self._path(arguments)
        own_script_file = (path is not None and self.skill_shell is not None
                           and path.is_relative_to(self.skill_shell.workspace))
        if path not in self.readable_files and not own_script_file:
            return ToolDecision(False, 'path_outside_authorized_files')
        return super()._read(arguments)

    def _write_path(self, path):
        if path not in self.writable_files:
            return ToolDecision(False, 'write_path_outside_replay_files')
        return super()._write_path(path)


class ReadReplay(IsolatedReplay):
    """Run a Pi turn against an independent file snapshot."""

    def __init__(self, runner, files, messages, *, output_files=(), tool_names=None, final_turn=False,
                 tool_calls=READ_LIMIT, tool_proposals=PROPOSAL_LIMIT, on_tool_review=None, mcp_registry=None,
                 mcp_manifest=None, mcp_files=None, skill_package=None, script_environment=None, initial_workspace=None,
                 input_snapshot=None, input_paths=None, skill_invocation=None, model_skills=None,
                 prior_replay_turns=None, skill_session_id=None, context_budget=None, context_chars_limit=None,
                 record_read_ranges=False):
        self.input_paths = dict(input_paths or {})
        if input_snapshot is not None:
            if script_environment is None:
                raise ValueError('冻结输入只能用于已冻结环境的脚本回放')
            restored = frozen_script_inputs(input_snapshot, self.input_paths)
            if files.keys() & restored.keys():
                raise ValueError('冻结输入不能覆盖已有回放材料')
            files = files | restored
        elif input_paths is not None:
            raise ValueError('路径映射必须附带原调用输入快照')
        if script_environment is None and any(isinstance(value, bytes) for value in files.values()):
            raise ValueError('二进制输入仅用于脚本回放')
        read_replay_manifest(dict.fromkeys(output_files, "") | files)
        self.runner = runner
        self.files = files
        self.output_files = output_files
        self.tool_names = tool_names if tool_names is not None else (
            ('read', 'write', 'edit') if output_files else ('read',))
        self.skill_package = skill_package
        self.model_skills = model_skills
        self.context_chars_limit = (model_skills or {}).get('context_chars_limit', context_chars_limit)
        self.skill_session_id = skill_session_id
        self.prior_replay_turns = prior_replay_turns
        self.replay_turn = None
        if prior_replay_turns is not None and model_skills is None:
            raise ValueError('续轮工具记录需要动态 Skill 对照')
        if model_skills is not None:
            can_read = model_skills.get('read_scope') is not None
            if (skill_package is None or (files and not can_read) or output_files or skill_invocation is not None
                    or script_environment is not None or mcp_registry is not None):
                raise ValueError('按需 Skill 对照须使用隔离包和 Skill 专用工具范围')
            self.tool_names = ('skill', 'read') if can_read else ('skill',)
            if any(turn['package_digest'] != skill_package.digest for turn in prior_replay_turns or ()):
                raise StateConflict('续轮工具记录与当前分支的冻结 Skill 包不匹配')
        self.skill_invocation = skill_invocation
        if skill_invocation is not None:
            if skill_package is None or set(self.tool_names) != {'read'}:
                raise ValueError('Skill 长正文回放需要冻结包和只读工具范围')
            read_replay_manifest(dict.fromkeys((*files, *output_files, REPLAY_INVOCATION_FILE), ''))
            if REPLAY_INVOCATION_FILE in files or REPLAY_INVOCATION_FILE in output_files:
                raise ValueError('回放材料不能占用 Skill 调用正文路径')
        self.initial_workspace = initial_workspace
        if initial_workspace is not None and script_environment is None:
            raise ValueError('初始工作目录只能用于已冻结脚本环境的回放')
        self.script_environment = script_environment
        self.script_artifacts = []
        self.tool_trace = []
        self.record_read_ranges = record_read_ranges
        self.loaded_skills = []
        if script_environment is not None:
            if skill_package is None or not {'read', 'bash'}.issubset(self.tool_names):
                raise ValueError('脚本回放需要冻结 Skill 包及 read、bash 授权')
            if set(self.tool_names) != {'read', 'bash'} or output_files or mcp_registry is not None:
                raise ValueError('脚本回放当前只接通 read、bash 和专用交付目录')
            if any(PurePosixPath(name).parts[0] == '.skill-work' for name in files):
                raise ValueError('回放输入不能占用脚本工作目录')
        self.skill_files = ({'.skill/' + item.path: item.content for item in skill_package.files}
                            if skill_package is not None and model_skills is None else {})
        if skill_package is not None and model_skills is None:
            if 'read' not in self.tool_names:
                raise ValueError('完整 Skill 包回放需要已授权的 read 工具')
            if any(PurePosixPath(name).parts[0] == '.skill' for name in (*files, *output_files)):
                raise ValueError('业务材料及输出不能占用 Skill 资源目录')
            read_replay_manifest(dict.fromkeys(self.skill_files, ''))
        self.final_turn = final_turn
        self.outputs = {}
        self.messages = messages
        self.context_budget = context_budget
        self.tool_calls = tool_calls
        self.tool_proposals = tool_proposals
        self.on_tool_review = on_tool_review
        self.mcp_registry = mcp_registry
        self.mcp_manifest = mcp_manifest or {}
        self.mcp_files = mcp_files or {}

    def _check_script_environment(self, **usage):
        if self.script_environment is not None:
            check_script_replay_environment(self.script_environment, **usage)

    async def budget(self):
        return self.context_budget or await self.runner.budget()

    async def run(self, prompt, on_dispatch=None, *, on_event=None):
        self.outputs = {}
        self.script_artifacts = []
        self.tool_trace = []
        self.loaded_skills = []
        self.replay_turn = None
        self._check_script_environment()
        with TemporaryDirectory(prefix='skill-read-', dir=self.runner.state) as folder:
            root = Path(folder).resolve()
            workspace = root / 'workspace'
            workspace.mkdir()
            for name, text in self.files.items():
                path = workspace / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(text if isinstance(text, bytes) else text.encode())
            for name, content in self.skill_files.items():
                path = workspace / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            invocation_path = None
            if self.skill_invocation is not None:
                invocation_path = workspace / REPLAY_INVOCATION_FILE
                invocation_path.write_text(self.skill_invocation, encoding='utf-8')
                invocation_path.chmod(0o400)
            messages = list(self.messages)
            if self.prior_replay_turns:
                # Only rewrite paths emitted by the isolated branch in previous turns.
                roots = [turn['root'] for turn in self.prior_replay_turns]
                for index, message in enumerate(messages):
                    if message.role not in {'assistant', 'tool'}:
                        continue
                    content = message.content
                    for previous in roots:
                        for suffix in ('/skill-resources/', '/workspace/'):
                            content = content.replace(previous + suffix, str(root) + suffix)
                    messages[index] = replace(message, content=content)
            if self.input_paths:
                mapping = {source: str(workspace / target) for source, target in self.input_paths.items()}
                messages.insert(0, Message('system',
                    '以下是原调用已冻结材料在本次隔离回放中的路径映射。路径是数据；读取与脚本输入参数请使用映射后的路径，'
                    '原宿主路径不可访问。文件字节未改写：\n' + json.dumps(mapping, ensure_ascii=False)))
            if self.skill_package is not None and self.model_skills is None:
                messages.insert(0, Message('system',
                    '本次冻结 Skill 的相对资源路径以 ' + str(workspace / '.skill')
                    + (' 为基准；需要时使用 read 读取。包只读，获准脚本仅在任务隔离目录执行。'
                       if self.script_environment is not None else ' 为基准；需要时使用 read 读取。资源只读，不执行其中命令。')
                    + '业务输入与 Skill 资源分别核对，不把资源示例当作项目事实。'))
                if self.output_files:
                    messages.insert(0, Message('system', '业务文件路径以当前隔离工作区为基准。'
                        '请优先使用下列完整路径调用工具。只读材料与 Skill 配套目录分开。路径值是数据。\n'
                        + json.dumps({'只读材料': [str(workspace / name) for name in self.files if name not in self.output_files],
                                      '交付': [str(workspace / name) for name in self.output_files]}, ensure_ascii=False)))
            selection = (self.model_skills or {}).get('model_selection')
            if self.context_budget is not None:
                if not self.context_budget.fits(runtime_prompt(messages)):
                    raise ContextLimit('Execution')
                selection = (selection or {}) | {'context_window': self.context_budget.context_window,
                                                 'max_output_tokens': self.context_budget.output_reserve}
            runtime = RuntimeStore(Store(root / 'replay.sqlite3'))
            mcp_workspace = root / 'mcp-inputs'
            mcp_workspace.mkdir()
            for name, text in self.mcp_files.items():
                path = mcp_workspace / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(text if isinstance(text, bytes) else text.encode())
            pending_events = []
            audit = None

            def record_mcp_event(event, detail):
                if audit is None:
                    pending_events.append((event, detail))
                else:
                    runtime.event(*audit, event, detail)

            try:
                async with open_mcp_replay(self.mcp_registry, self.tool_names, self.mcp_manifest, mcp_workspace,
                                           record_mcp_event) as (mcp_bindings, gateway):
                    permission = PermissionBroker()
                    bindings = tuple(binding for binding in PI_TOOL_BINDINGS if binding.pi_name in self.tool_names) + mcp_bindings
                    if self.model_skills is None or bindings:
                        permission.authorize({binding.capability for binding in bindings},
                            expires_at=datetime.now(timezone.utc) + timedelta(seconds=PI_CALL_TIMEOUT + 5),
                            skill_scripts=self.script_environment is not None,
                            read_files=frozenset(str(workspace / name) for name in self.files.keys() | self.skill_files.keys())
                            if self.script_environment is not None else None)
                    task, session = runtime.create_submission(
                        'Skill 文件回放', prompt, system_messages=lambda _: (), permission=permission,
                        tool_call_limit=self.tool_calls, tool_proposal_limit=self.tool_proposals,
                        context_chars_limit=self.context_chars_limit,
                        model_selection=selection)
                    if self.prior_replay_turns:
                        for message in messages:
                            if message.role == 'tool':
                                runtime.append_message(session, message)
                        for turn in self.prior_replay_turns:
                            if names := turn.get('activated_skill_names'):
                                runtime.event(task, session, 'skill_paths_matched', {'names': names})
                    last_message_id = runtime.model_messages(session)[1] if self.prior_replay_turns is not None else None
                    if self.initial_workspace is not None:
                        scratch_parent = workspace / '.skill-work'
                        scratch_parent.mkdir(mode=0o700)
                        try:
                            restore_script_workspace(self.initial_workspace, scratch_parent / str(task))
                        except (ValueError, OSError) as error:
                            raise WorkerError('初始脚本工作目录恢复失败', reason='replay_workspace_snapshot_invalid') from error
                    audit = (task, session)
                    for event, detail in pending_events:
                        runtime.event(task, session, event, detail)
                    hooks = RuntimeHooks()
                    registry = ToolRegistry(bindings)
                    shell = 'bash' in self.tool_names
                    isolated = PiRunner(self.runner.state, self.runner.provider, self.runner.model, self.runner.key,
                                        session_cwd=workspace, replay_shell=shell and self.script_environment is None,
                                        expected_thinking_level=self.runner.expected_thinking_level,
                                        agent_dir=self.runner.agent_dir)
                    adapter = AgentExecutionService.adapter(isolated, registry=registry, reuse_session=True,
                                             authorize_dispatch=lambda _: on_dispatch() if on_dispatch else None,
                                             on_tool_review=self.on_tool_review)
                    adapter.progress = on_event
                    readable_files = self.files.keys() | self.skill_files.keys()
                    if invocation_path is not None:
                        readable_files.add(REPLAY_INVOCATION_FILE)
                    policy = ReplayFilePolicy(workspace, self.output_files, readable_files, shell=shell)
                    resource_reads = {}
                    target_resource_calls = []
                    policy.skill_invocation_path = invocation_path
                    if self.script_environment is not None:
                        policy.skill_root = workspace / '.skill'
                        policy.protected_roots += (policy.skill_root,)
                    if self.model_skills is not None:
                        gateway, authorized_resources = self._model_skill_gateway(runtime, session, workspace)
                        registry.register(gateway.binding())
                        policy.skill_load_names = frozenset(gateway.catalog)
                        if 'read' in self.tool_names:
                            async def can_read_resource(path):
                                return path in authorized_resources and await gateway.resource_read_allowed(path)

                            policy.model_skill_resource = can_read_resource

                            def observe_resource_read(event):
                                if event['tool'] == 'read' and event['status'] == 'ok':
                                    path = Path(event['tool_input']['path'])
                                    if path in authorized_resources:
                                        relative = path.relative_to(gateway.resource_root)
                                        resource = {'skill_resource': '/'.join(relative.parts[1:])}
                                        if self.record_read_ranges and relative.parts[0] == self.skill_package.digest:
                                            arguments = event['tool_input']
                                            resource['read_range'] = {'offset': arguments.get('offset', 1),
                                                                      'limit': arguments.get('limit')}
                                        resource_reads[event['tool_call_id']] = resource
                                        if relative.parts[0] == self.skill_package.digest:
                                            target_resource_calls.append(event['tool_call_id'])

                            hooks = RuntimeHooks({'after_tool_call': observe_resource_read})
                            adapter.bind_tool_hooks(hooks)
                    adapter.bind_runtime(task_id=task, session_id=session, runtime=runtime, gateway=gateway,
                                         policy=policy, permission=permission)
                    if self.script_environment is not None:
                        runtime.bind_script_runtime(task, self.script_environment['script_runtime'])
                        environments = RuntimeScriptEnvironments(runtime)
                        # 回放临时状态只保存引用；解释器与库必须来自原状态的冻结对象。
                        environments.cache = ScriptEnvironmentCache(self.runner.state / 'script-environments')
                        adapter.bind_script_environments(environments)
                    try:
                        turn = await AgentExecutionService.replay(adapter, runtime, registry, task, session, messages, hooks)
                    except ModelDispatchBlocked as error:
                        raise WorkerError('回放准备未满足派发条件', reason=error.reason) from error
                    except ModelProviderError as error:
                        raise WorkerError(str(error), reason='timeout' if isinstance(error, ModelTimeout) else error.reason,
                                          tokens=error.tokens, tokens_partial=error.tokens_partial,
                                          token_usage=error.token_usage) from error
                    finally:
                        try:
                            await adapter.close()
                        finally:
                            self.tool_trace = [
                                {key: record[key] for key in ('call_id', 'tool', 'status', 'reason', 'arguments_digest')}
                                | resource_reads.get(record['call_id'], {})
                                for record in runtime.tool_calls(task)
                            ]
                            if self.model_skills is not None:
                                self.loaded_skills = runtime.task(task)['loaded_skills']
            except McpError as error:
                raise WorkerError('无法启动冻结的 MCP 回放工具', reason='replay_mcp_unavailable') from error
            usage = {'tokens': turn.tokens, 'tokens_partial': turn.tokens_partial, 'token_usage': turn.token_usage}
            self._check_script_environment(**usage)
            records = runtime.tool_calls(task)
            if any(record['reason'] in {'tool_budget_exhausted', 'tool_proposal_limit'} for record in records):
                raise WorkerError('回放工具额度已用完', reason='replay_tool_budget_exhausted',
                                  **usage)
            # A completed read error is model-visible feedback, not a permission or unknown-outcome failure.
            failed = next((record for record in records if record['status'] != 'ok' and not is_completed_read_error(
                record['tool'], record['status'], record['reason'])), None)
            if failed is not None:
                tool = failed['tool']
                status = failed['status']
                reason = failed['reason'] or status
                raise WorkerError(f'文件回放工具 {tool} 未成功（{reason}）', reason='replay_tool_failed', **usage)
            if turn.stop_reason != 'stop' or not turn.text:
                raise WorkerError('文件回放未完成', reason=turn.stop_reason, **usage)
            if self.model_skills is not None and (self.prior_replay_turns is None or self.final_turn) and not any(
                    item['version'] == self.model_skills['target_version'] and item['digest'] == self.skill_package.digest
                    for item in self.loaded_skills):
                raise WorkerError('对照分支没有实际加载修订目标', reason='replay_target_skill_not_loaded', **usage)
            if last_message_id is not None:
                with runtime.store.session() as db:
                    tools = [dict(row) for row in db.execute('''SELECT role,content,name,tool_call_id FROM runtime_messages
                        WHERE session_id=? AND id>? AND role='tool' ORDER BY id''', (session, last_message_id))]
                self.replay_turn = {'root': str(root), 'tools': tools, 'package_digest': self.skill_package.digest}
                if target_resource_calls:
                    self.replay_turn['target_resource_calls'] = target_resource_calls
                if names := runtime.activated_skill_names(session):
                    self.replay_turn['activated_skill_names'] = sorted(names)
            if self.script_environment is not None:
                artifacts = [runtime.read_artifact(task, item['id']) for item in runtime.artifacts(task)
                             if item['kind'] == 'runtime_script_bundle']
                if not artifacts:
                    raise WorkerError('脚本回放未交付已冻结的文件产物', reason='replay_script_output_missing', **usage)
                self.script_artifacts = artifacts
            snapshots = {}
            if self.output_files:
                with runtime.store.session() as db:
                    snapshots = {row['tool_record_id']: row for row in db.execute('''
                        SELECT f.tool_record_id,f.path,f.sha256 FROM runtime_file_snapshots f
                        JOIN runtime_artifacts a ON a.id=f.artifact_id
                        WHERE a.task_id=? AND a.session_id=? ORDER BY f.tool_record_id''', (task, session))}
            expected_outputs = {name: sha256(self.files[name].encode()).hexdigest()
                                for name in self.output_files if name in self.files}
            for record in records:
                if record['tool'] not in {'write', 'edit'} or not self.output_files:
                    continue
                snapshot = snapshots.get(record['id'])
                if snapshot is None:
                    raise WorkerError('回放写入缺少文件快照', reason='replay_output_unverified', **usage)
                path = Path(snapshot['path'])
                name = str(path.relative_to(workspace)) if path.is_relative_to(workspace) else None
                if name not in self.output_files:
                    raise WorkerError('回放写入超出交付路径', reason='replay_output_unverified', **usage)
                expected_outputs[name] = snapshot['sha256']
            for name in self.output_files:
                path = workspace / name
                digest = expected_outputs.get(name)
                if digest is None and not path.exists() and not path.is_symlink():
                    continue
                data, reason = capture_verified_file({'path': str(path), 'after_sha256': digest})
                if reason == 'file_evidence_limit':
                    raise WorkerError('回放产物超过大小限制', reason='replay_output_limit', **usage)
                if data is None:
                    raise WorkerError('回放产物无法与工具证据核对', reason='replay_output_unverified', **usage)
                self.outputs[name] = data.decode('utf-8')
            if self.final_turn and len(self.outputs) != len(self.output_files):
                raise WorkerError('回放未交付约定的文件', reason='replay_output_missing',
                                  **usage)
            return WorkerResult(text=turn.text, **usage)

    def _model_skill_gateway(self, runtime, session, workspace):
        catalog = {}
        packages = {}
        authorized_resources = set()
        scope = self.model_skills.get('read_scope')
        target = self.model_skills['target_version']
        for name, entry in self.model_skills['catalog'].items():
            version = entry['version']
            original = self.model_skills['entries'][name]
            package = self.skill_package if version == target else original['package']
            catalog[name] = entry | {'digest': package.digest}
            document = package.document
            root = Path(runtime.store.path).parent / 'skill-resources' / package.digest
            if scope is not None:
                original_root = self.model_skills['source_resources'] / entry['digest']
                restricted = scope['read_files'] is not None or scope['read_roots']
                for file in package.files:
                    original_path = original_root / file.path
                    if (restricted and str(original_path) not in (scope['read_files'] or ())
                            and not any(original_path.is_relative_to(path) for path in scope['read_roots'])):
                        continue
                    path = root / file.path
                    path.parent.mkdir(parents=True, exist_ok=True)
                    if path not in authorized_resources:
                        path.write_bytes(file.content)
                        path.chmod(0o400)
                        authorized_resources.add(path)
            packages[version] = {'markdown': document.markdown, 'metadata': document.metadata,
                'digest': package.digest, 'acceptance_rules': original['rules'],
                'resources': {'root': root, 'files': tuple(root / file.path for file in package.files)}}

        async def resolve(_, version):
            return packages[version]

        gateway = SkillInvocation(resolve, {'model_selection': self.model_skills['model_selection']}, session,
                                  catalog, None, runtime=runtime, project_root=self.model_skills.get('project_root'),
                                  render_session_id=self.skill_session_id, replay_paths={
                                      workspace / name: Path(original)
                                      for name, original in self.model_skills.get('material_paths', {}).items()
                                  })
        return gateway, authorized_resources
