import asyncio
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from copy import copy
import json
import logging
import os
from pathlib import Path
import re
import signal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ...domain.usage import TokenUsage
from ...runtime.context import ContextBudget, ContextLimit
from ...persistence.database import StateConflict
from ...config import settings
from .provider_health import provider_request
from .admission import model_admission

ROOT = Path(__file__).resolve().parents[4]
# An edit can carry two 256 KiB strings, each expanded up to sixfold by JSON escaping.
PI_FRAME_LIMIT = 4 * 1024 * 1024
PI_CALL_TIMEOUT = settings().model_request_timeout_seconds
PI_THINKING_CHANGED = '冻结的评测推理级别已变化，请恢复原配置后续跑'
PI_SETTINGS = {'retry': {'provider': {'maxRetries': 0}}, 'cacheWarming': 'off', 'transport': 'sse'}
PI_SETTINGS_ERROR = '请将 Pi 的 settings.json 配置为关闭 provider 重试和缓存预热，并使用 SSE 传输'
PI_AUTH_ERROR = '模型服务鉴权失败（HTTP 401）；请检查当前供应商的 API 密钥'


class WorkerError(RuntimeError):
    def __init__(self, message, *, reason='failed', tokens=None, tokens_partial=False, token_usage=None, partial_text=None,
                 retry_after=None, deferred=False):
        super().__init__(message)
        self.reason = reason
        self.deferred = deferred
        self.retry_after = retry_after if type(retry_after) is int and 0 < retry_after < 2**53 else None
        self.partial_text = partial_text
        self.tokens = tokens
        self.tokens_partial = tokens_partial
        self.token_usage = TokenUsage.model_validate(token_usage) if token_usage is not None else None


def _provider_failure(record):
    code = record['error']
    usage = {key: record[key] for key in ('tokens', 'tokens_partial', 'token_usage') if key in record}
    if message := provider_failure_message(code):
        return WorkerError(message, reason=code, retry_after=record.get('retry_after'), **usage)


def provider_failure_message(code):
    """入口共用已知失败原因，不将未知供应商响应当作展示文案。"""
    if not isinstance(code, str):
        return None
    if code == 'provider_authentication':
        return PI_AUTH_ERROR
    messages = {
        'model_budget': '模型请求额度已用完或不可用，请核对额度后再重试',
        'provider_error': '模型请求失败，Pi 未提供 HTTP 状态码',
        'provider_connection': '模型服务连接失败或响应流中断',
        'provider_timeout': '模型服务客户端请求超时',
        'provider_quota_exhausted': '模型供应商额度已耗尽',
        'provider_overloaded': '模型服务在响应流中报告过载',
        'provider_protocol': '模型协议状态错误，请核对会话和工具调用记录',
        'provider_context_limit': '模型服务拒绝了超出上下文上限的请求',
    }
    if code in messages:
        return messages[code]
    if match := re.fullmatch(r'provider_http_([45][0-9]{2})', code):
        return f'模型服务返回 HTTP {match[1]}'


class InboxSelection(BaseModel):
    model_config = {'extra': 'forbid'}
    source: Literal['search', 'shown']
    positions: list[Annotated[int, Field(strict=True, ge=1, le=100)]] = Field(default_factory=list, max_length=16)
    together: bool = Field(default=False, strict=True)

    @model_validator(mode='after')
    def check_positions(self):
        if self.positions and (self.source != 'shown' or len(set(self.positions)) != len(self.positions)):
            raise ValueError('只能引用当前列表中的不同材料')
        return self


class WorkOperation(BaseModel):
    attachment_indices: list[Annotated[int, Field(strict=True, ge=1, le=16)]] | None = Field(default=None, max_length=16)
    resource_quotes: list[Annotated[str, Field(min_length=1, max_length=4096, pattern=r'\S')]] | None = Field(default=None, max_length=12)
    depends_on: list[Annotated[int, Field(strict=True, ge=1, le=12)]] | None = Field(default=None, min_length=1, max_length=11)
    model_config = ConfigDict(extra='forbid')
    kind: Literal['new_task', 'task_append', 'task_control', 'task_query', 'reference', 'fork', 'ambiguous']
    fragment: str = Field(min_length=1, max_length=100_000, pattern=r'\S')
    target: str = Field(default='', max_length=4096)
    workspace: str | None = Field(default=None, min_length=1, max_length=4096, pattern=r'\S')
    display_title: str | None = Field(default=None, max_length=40)
    goal_summary: str | None = Field(default=None, max_length=160)
    reply_mode: Literal['card', 'direct', 'brief'] | None = None
    title: str | None = Field(default=None, max_length=200)
    pinned: bool | None = Field(default=None, strict=True)
    source_file: str | None = Field(default=None, max_length=255)
    context_quotes: list[Annotated[str, Field(min_length=1, max_length=512, pattern=r'\S')]] | None = Field(default=None, min_length=1, max_length=12)
    outputs: list[Annotated[str, Field(min_length=1, max_length=255)]] | None = Field(default=None, min_length=1, max_length=64)
    requires_file: bool | None = Field(default=None, strict=True)
    fresh_context: bool | None = Field(default=None, strict=True)
    replace_current: bool | None = Field(default=None, strict=True)
    operation: Literal['pause', 'resume', 'retry', 'cancel', 'update', 'pin', 'expand', 'collapse', 'deny_tool', 'priority_high', 'priority_normal', 'priority_low', 'inspect', 'summarize'] | None = None

    @model_validator(mode='after')
    def validate_kind(self):
        if self.workspace and self.kind not in {'task_control', 'task_query', 'task_append', 'reference', 'fork'}:
            raise ValueError('工作区筛选只适用于已有任务')
        if self.context_quotes and not self.fresh_context and self.kind not in {'new_task'}:
            raise ValueError('只有新工作或重建时可摘录材料')
        if self.outputs:
            if self.requires_file is False:
                raise ValueError('仅回复文字不能同时指定文件交付')
            self.requires_file = True
        if self.requires_file and self.kind not in {'new_task', 'task_append', 'reference', 'fork'}:
            raise ValueError('仅新建或续办工作可指定文件交付')
        if self.replace_current and (self.kind != 'task_append' or self.fresh_context):
            raise ValueError('替换当前要求只适用于未变更材料范围的续办')
        if self.fresh_context and self.kind not in {'task_append'}:
            raise ValueError('干净重建只适用于已有任务的续办')
        if self.source_file is not None and self.kind not in {'reference', 'fork'}:
            raise ValueError('只有引用或派生可指定来源文件')
        if (self.title or self.pinned is not None) and self.kind not in {'new_task', 'reference', 'fork'}:
            raise ValueError('只有新建任务可指定名称和固定展示')
        query = self.operation in ('inspect', 'summarize')
        if ((self.kind == 'task_query') != query or
                (self.kind == 'task_control') != (self.operation is not None and not query)):
            raise ValueError('操作和工作类型不匹配')
        return self


class DiscussionChoice(BaseModel):
    model_config = ConfigDict(extra='forbid')
    decision: str = Field(min_length=2, max_length=120, pattern=r'^[^\r\n]+$')
    option: str = Field(min_length=2, max_length=120, pattern=r'^[^\r\n]+$')


class WorkRoute(BaseModel):
    skill_hint: str | None = Field(default=None, min_length=1, max_length=256)
    choice: DiscussionChoice | None = None
    model_config = ConfigDict(extra='forbid')
    # One envelope is shared by the main session, CLI, desktop and WeChat.
    # `manage_work` uses the same envelope for read-only work navigation and
    # confirmation-gated task controls; it never executes the control itself.
    action: Literal['current', 'project', 'resume', 'manage_work', 'client_control', 'draft', 'discussion', 'batch', 'reference', 'fork']
    shared_prefix: str | None = Field(default=None, max_length=4096)
    shared_suffix: str | None = Field(default=None, max_length=4096)
    operations: list[WorkOperation] | None = Field(default=None, min_length=2, max_length=12)
    target: str = Field(default='', max_length=4096)
    workspace: str | None = Field(default=None, min_length=1, max_length=4096, pattern=r'\S')
    display_title: str | None = Field(default=None, max_length=40)
    goal_summary: str | None = Field(default=None, max_length=160)
    reply_mode: Literal['card', 'direct', 'brief'] | None = None
    title: str | None = Field(default=None, max_length=200)
    pinned: bool | None = Field(default=None, strict=True)
    source_file: str | None = Field(default=None, max_length=255)
    context_quotes: list[Annotated[str, Field(min_length=1, max_length=512, pattern=r'\S')]] | None = Field(default=None, min_length=1, max_length=12)
    outputs: list[Annotated[str, Field(min_length=1, max_length=255)]] | None = Field(default=None, min_length=1, max_length=64)
    requires_file: bool | None = Field(default=None, strict=True)
    fresh_context: bool | None = Field(default=None, strict=True)
    replace_current: bool | None = Field(default=None, strict=True)
    materials: InboxSelection | None = None
    progress: bool | None = Field(default=None, strict=True)
    reference: int | None = Field(default=None, gt=0, le=2**63-1, strict=True)
    next_topic: str | None = Field(default=None, min_length=1, max_length=64, pattern=r'^[^\n\r]+$')
    quote: str | None = Field(default=None, min_length=1, max_length=2000, pattern=r'\S')
    topics: list[Annotated[str, Field(min_length=1, max_length=100, pattern=r'\S')]] | None = Field(default=None, min_length=2, max_length=8)
    scope: Literal['all', 'focused', 'previous', 'latest'] | None = None
    recent_count: int | None = Field(default=None, ge=1, le=8, strict=True)
    state: Literal['active', 'attention', 'paused', 'completed', 'failed', 'blocked', 'running', 'cancelled'] | None = None
    days_ago: int | None = Field(default=None, ge=0, le=36500, strict=True)
    operation: Literal['inspect', 'summarize', 'pause', 'resume', 'retry',
                       'cancel', 'update', 'focus', 'approve', 'pin', 'expand', 'collapse', 'deny_tool', 'priority_high', 'priority_normal', 'priority_low'] | None = None


    @model_validator(mode='after')
    def validate_route(self):
        if self.recent_count is not None and (self.operation not in {'inspect', 'summarize'} or self.topics
                                              or self.scope not in {None, 'latest'}):
            raise ValueError('最近数量只能用于只读查询，不与多主题、全部或焦点定位混用')
        if self.topics and (self.operation not in {'inspect', 'summarize'} or self.target.strip()
                            or self.scope not in {None, 'latest', 'all'}):
            raise ValueError('多个主题只能用于只读查询，不能同时指定单个目标或焦点')
        if self.workspace and self.action not in {'manage_work', 'resume', 'reference', 'fork'}:
            raise ValueError('工作区筛选只适用于已有任务')
        if self.action == 'discussion':
            if not (self.display_title or '').strip() or self.model_fields_set - {'action', 'display_title', 'context_quotes', 'choice'}:
                raise ValueError('讨论只能提供主题和引用，不能附带任务操作')
            return self
        if self.choice is not None:
            raise ValueError('只有讨论可以标注已选方案')
        if self.context_quotes and not self.fresh_context and self.action not in {'current', 'project'}:
            raise ValueError('只有新工作或重建时可摘录材料')
        if self.outputs:
            if self.requires_file is False:
                raise ValueError('仅回复文字不能同时指定文件交付')
            self.requires_file = True
        if self.requires_file and self.action not in {'resume', 'current', 'project', 'reference', 'fork'}:
            raise ValueError('仅新建或续办工作可指定文件交付')
        if self.replace_current and (self.action != 'resume' or self.fresh_context):
            raise ValueError('替换当前要求只适用于未变更材料范围的续办')
        if self.fresh_context and self.action != 'resume':
            raise ValueError('干净重建只适用于已有任务的续办')
        if self.source_file is not None and self.action not in {'reference', 'fork'}:
            raise ValueError('只有引用或派生可指定来源文件')
        if (self.title or self.pinned is not None) and self.action not in {'current', 'project', 'reference', 'fork'}:
            raise ValueError('只有新建任务可指定名称和固定展示')
        if (self.action == 'batch') != (self.operations is not None):
            raise ValueError('复合委托必须包含有序操作')
        if (self.shared_prefix or self.shared_suffix) and not self.operations:
            raise ValueError('只有复合委托可携带共同要求')
        if self.operations and (self.target or self.progress is not None):
            raise ValueError('复合委托只能逐项指定目标')
        if self.action == 'draft' and (self.target or self.progress is not None):
            raise ValueError('文稿回复不能附带操作')
        if (self.materials is not None) != (self.action == 'client_control' and self.target.startswith('inbox.')):
            raise ValueError('收件箱提案必须且只能指定材料范围')
        if self.next_topic and (self.action != 'client_control' or self.target not in {
                'conversation.hold', 'conversation.wait', 'conversation.review', 'conversation.finish', 'conversation.cancel_item'}):
            raise ValueError('请先明确当前话题的处理方式')
        if self.action == 'client_control':
            from ...domain.client_controls import validate_control
            validate_control(self.target, self.reference, self.quote)
        elif self.quote is not None or self.reference is not None:
            raise ValueError('工作提案不能携带本机控制参数')
        if (self.action == 'manage_work') != (self.operation is not None):
            raise ValueError('工作控制必须指定操作，委托不能附带控制操作')
        if self.action != 'manage_work' and any(v is not None for v in (self.scope, self.state, self.days_ago)):
            raise ValueError('工作筛选条件不能用于委托')
        if self.action in {'manage_work', 'client_control'} and self.progress is not None:
            raise ValueError('工作控制不能新建跟进')
        if self.action == 'current' and self.target:
            raise ValueError('当前目录不接受额外目标')
        if self.action in ('project', 'resume', 'reference', 'fork') and (not self.target.strip() or '://' in self.target):
            raise ValueError('请指定有效的项目名称或路径')
        return self


class WorkerResult(BaseModel):
    model_config = ConfigDict(extra='forbid')
    text: str = Field(min_length=1, max_length=100_000)
    tokens: int | None = Field(default=None, gt=0, strict=True)
    tokens_partial: bool = False
    token_usage: TokenUsage | None = None
    delegation: WorkRoute | None = None



def _worker_result(record):
    try:
        if isinstance(record, (bytes, str)):
            record = json.loads(record)
        return WorkerResult.model_validate(record)
    except (ValidationError, ValueError) as error:
        invalid_proposal = False
        if isinstance(error, ValidationError):
            # 不记录模型原文、工具参数或未知字段名。
            issues = error.errors(include_input=False, include_context=False, include_url=False)
            invalid_proposal = bool(issues) and all(item['loc'][:1] == ('delegation',) for item in issues)
            if invalid_proposal and isinstance(record, dict) and isinstance(record.get('delegation'), dict):
                fields = sorted(WorkRoute.model_fields.keys() & record['delegation'].keys())
                # Distinguish per-item validation from an invalid envelope without logging user data.
                positions = [loc[2] for item in issues[:5] if (loc := item['loc'])[:2] == ('delegation', 'operations')
                             and len(loc) > 2 and isinstance(loc[2], int)]
                logging.getLogger(__name__).warning('Invalid proposal fields present: %s, invalid item indices: %s',
                                                    fields, positions)
            logging.getLogger(__name__).warning('Pi result validation failed: %s', [
                (item['loc'][:1] == ('delegation',), item['type']) for item in issues[:5]])
        usage = {}
        if isinstance(record, dict):
            for field in ('tokens', 'tokens_partial', 'token_usage'):
                if field in record:
                    with suppress(ValidationError):
                        usage[field] = getattr(WorkerResult(text='-', **{field: record[field]}), field)
        if invalid_proposal:
            raise WorkerError('任务提案未通过校验', reason='invalid_work_proposal', **usage) from None
        raise _provider_failure({'error': 'provider_protocol', **usage}) from error


def _output_limit(record):
    partial = record.get('partial_text')
    if partial is not None:
        partial = WorkerResult(text=partial).text if partial != '' else None
    return WorkerError('Pi reached the model output limit without completing the artifact',
                       reason='output_limit', tokens=record['tokens'], tokens_partial=record['tokens_partial'],
                       token_usage=record.get('token_usage'), partial_text=partial)


class TurnClock:
    """只排除 Runtime 主动暂停的时间；流式输出和工具活动不延长时限。"""

    def __init__(self):
        self.deadline = None
        self.remaining = None
        self.waiters = 0
        self.retry_until = None

    def timeout(self):
        if self.retry_until is None:
            return PI_CALL_TIMEOUT
        return max(0, self.retry_until - asyncio.get_running_loop().time())

    @contextmanager
    def bind(self):
        token = _clock.set(self)
        try:
            yield
        finally:
            self.deadline = None
            _clock.reset(token)

    @contextmanager
    def suspended(self):
        deadline = self.deadline
        if not self.waiters and deadline is not None and not deadline.expired():
            self.remaining = max(0, deadline.when() - asyncio.get_running_loop().time())
            deadline.reschedule(None)
        self.waiters += 1
        try:
            yield
        finally:
            self.waiters -= 1
            if not self.waiters and deadline is not None and self.deadline is deadline and not deadline.expired():
                deadline.reschedule(asyncio.get_running_loop().time() + self.remaining)

    def start_turn(self):
        # 重试的首次 turn_start 仍沿用原请求时限；之后的新工具轮次才重新计时。
        timeout = self.timeout()
        self.retry_until = None
        if self.waiters:
            self.remaining = timeout
        else:
            self.deadline.reschedule(asyncio.get_running_loop().time() + timeout)


_clock = ContextVar('pi_turn_clock', default=None)


class PiRunner:
    def __init__(self, state: Path, provider: str, model: str, key: tuple[str, str] | None, *,
                 session_cwd: Path | None = None, replay_shell: bool = False, expected_thinking_level: str | None = None,
                 agent_dir: Path | None = None, default_thinking_level: str | None = None):
        self.document_id: str | None = None
        self.state = state
        self.session_cwd = session_cwd
        self.replay_shell = replay_shell
        self.expected_thinking_level = expected_thinking_level
        self.provider = provider
        self.model = model
        self.key = key
        self.agent_dir = agent_dir or state / 'pi'
        self.default_thinking_level = default_thinking_level

    def for_evaluation(self, thinking_level):
        runner = copy(self)
        runner.expected_thinking_level = thinking_level
        return runner

    def check_model_budget(self):
        budget = self.state / 'model-budget'
        if budget.is_dir():
            try:
                limit = int((budget / 'limit').read_text())
                available = limit > 0 and not (budget / str(limit)).exists()
            except (OSError, ValueError):
                available = False
            if not available:
                raise WorkerError('模型请求额度已达到上限或额度记录不可用', reason='model_budget')

    async def run(self, prompt, on_dispatch=None, *, images=(), extra_env=None, on_event=None):
        async with model_admission():
            self.check_model_budget()
            with provider_request(self, WorkerError):
                stdout = await self.exchange({'prompt': prompt, **({'images': list(images)} if images else {})}, on_dispatch, extra_env=extra_env, on_event=on_event)
                records = [line for line in stdout.splitlines() if line.strip()]
                if not records:
                    raise WorkerError('Pi returned no structured result')
                return _worker_result(records[-1])

    async def open_session(self, *, extra_env=None):
        return PiSession(self, self._prepare_environment(extra_env))

    async def budget(self, *, switch_to=None):
        request = {'probe': True}
        if switch_to is not None:
            request['switch_to'] = switch_to
        async with model_admission(probe=True):
            model = json.loads(await self.exchange(request))['model']
        if (not model or (model['provider'], model['id']) != (self.provider, switch_to or self.model)
                or model['context_window'] <= 0 or model['output_reserve'] <= 0):
            raise WorkerError('Configured Pi model context limits are unavailable')
        return ContextBudget(model['context_window'], model['output_reserve'], model['thinking_level'])

    async def exchange(self, request, on_dispatch=None, *, extra_env=None, on_event=None):
        bin_dir = ROOT / 'node_modules/.bin'
        env = self._prepare_environment(extra_env)
        try:
            process = await asyncio.create_subprocess_exec(
                bin_dir / 'node', ROOT / 'src/pi/adapter.mts', cwd=self.session_cwd or self.state, env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, start_new_session=True, limit=PI_FRAME_LIMIT,
            )
        except OSError as error:
            raise WorkerError('Cannot start the local Pi adapter; check npm dependencies') from error

        return await self._exchange_process(process, request, on_dispatch, on_event)

    def _prepare_environment(self, extra_env=None):
        bin_dir = ROOT / 'node_modules/.bin'
        settings = self.agent_dir / 'settings.json'
        try:
            settings.parent.mkdir(mode=0o700, exist_ok=True)
            try:
                with settings.open('x', encoding='utf-8') as stream:
                    config = PI_SETTINGS.copy()
                    if self.default_thinking_level is not None:
                        config['defaultThinkingLevel'] = self.default_thinking_level
                    json.dump(config, stream)
            except FileExistsError:
                pass
            with settings.open(encoding='utf-8') as stream:
                config = json.load(stream)
            retries = config['retry']['provider']['maxRetries']
            if (type(retries) is not int or retries != 0 or config['cacheWarming'] != 'off'
                    or config['transport'] != 'sse'):
                raise ValueError(PI_SETTINGS_ERROR)
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise WorkerError(PI_SETTINGS_ERROR, reason='pi_settings') from error
        env = {
            'PATH': f'{bin_dir}{os.pathsep}{os.defpath}',
            'HOME': str(self.state), 'PI_CODING_AGENT_DIR': str(self.agent_dir),
            'PI_OFFLINE': '1', 'PI_TELEMETRY': '0',
            'PERSONAL_AI_PROVIDER': self.provider, 'PERSONAL_AI_MODEL': self.model,
        }
        budget = self.state / 'model-budget'
        if budget.is_dir():
            env['PERSONAL_AI_MODEL_BUDGET'] = str(budget)
        if self.key:
            env[self.key[0]] = self.key[1]
        if self.default_thinking_level is not None:
            env['PERSONAL_AI_THINKING_LEVEL'] = self.default_thinking_level
        if self.expected_thinking_level is not None:
            env['PERSONAL_AI_EXPECTED_THINKING_LEVEL'] = self.expected_thinking_level
        if self.document_id:
            env['PERSONAL_AI_DOCUMENT_ID'] = self.document_id
        if self.replay_shell:
            env['PERSONAL_AI_REPLAY_SHELL'] = '1'
        if extra_env:
            env.update({key: str(value) for key, value in extra_env.items()})
        return env

    async def _exchange_process(self, process, request, on_dispatch, on_event):

        stopping = False

        async def communicate():
            try:
                process.stdin.write(json.dumps(request).encode() + b'\n')
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                # Exit status below is the source of truth for a child that closed early.
                pass
            blocked = None

            async def read_frame():
                nonlocal blocked
                try:
                    return await process.stdout.readline()
                except ValueError:
                    blocked = blocked or WorkerError('Pi 输出帧超过大小上限')
                    with suppress(ProcessLookupError):
                        process.terminate()
                    await process.stdout.read()
                    return b''

            async def read_output():
                nonlocal blocked
                first = await read_frame()
                if first == b'{"ready_to_dispatch":true}\n':
                    first = b''
                    if not stopping:
                        try:
                            if on_dispatch is not None:
                                on_dispatch()
                        except Exception as error:
                            blocked = error
                            process.stdin.close()
                        else:
                            process.stdin.write(b'{"dispatch":true}\n')
                output = bytearray()
                line = first or await read_frame()
                while line:
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        record = {}
                    if record == {'model_turn_started': True}:
                        if not stopping and blocked is None and not deadline.expired():
                            clock.start_turn()
                    elif 'event' in record:
                        if on_event is not None and not stopping and blocked is None:
                            try:
                                on_event(record['event'])
                            except Exception as error:
                                blocked = error
                                with suppress(ProcessLookupError):
                                    process.terminate()
                    else:
                        output.extend(line)
                    line = await read_frame()
                return bytes(output)

            stdout, _ = await asyncio.gather(read_output(), process.stderr.read())
            await process.wait()
            if blocked is not None and not stopping:
                raise blocked
            return stdout

        clock = _clock.get() or TurnClock()
        clock.deadline = deadline = asyncio.timeout(clock.timeout())
        exchange = asyncio.create_task(communicate())
        try:
            async with deadline:
                stdout = await asyncio.shield(exchange)
        except (asyncio.CancelledError, TimeoutError) as error:
            stopping = True
            if process.returncode is None:
                process.terminate()
            try:
                stdout = await asyncio.wait_for(asyncio.shield(exchange), 2)
            except TimeoutError:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                stdout = await exchange
            if isinstance(error, TimeoutError):
                raise WorkerError('Pi exceeded the per-call time limit', reason='timeout') from error
            raise
        finally:
            process.stdin.close()
        records = [line for line in stdout.splitlines() if line.strip()]
        last = records[-1] if records else b''
        if process.returncode:
            if last.startswith((b'{"error":"provider_', b'{"error":"model_budget"')):
                if failure := _provider_failure(json.loads(last)):
                    raise failure
            if last == b'{"error":"thinking_level_changed"}':
                raise StateConflict(PI_THINKING_CHANGED)
            if last == b'{"error":"context_limit"}':
                raise ContextLimit('Model request')
            if last.startswith(b'{"error":"worker_incomplete",'):
                record = json.loads(last)
                raise WorkerError('Pi did not complete; check the configured provider and model',
                                  **{key: record[key] for key in ('tokens', 'tokens_partial', 'token_usage') if key in record})
            if last.startswith(b'{"error":"output_limit",'):
                raise _output_limit(json.loads(last))
            raise WorkerError('Pi did not complete; check the configured provider and model')
        return b'\n'.join(records)


class PiSession:
    """A short-lived in-process Pi session shared by sequential model turns."""

    def __init__(self, runner: PiRunner, env):
        self.runner = runner
        self.env = env
        self.process = None
        self._stderr_task = None
        self.closed = False
        self.steering_ready = False
        self.pending_steers = {}

    def steer(self, steer_id, text):
        if not self.steering_ready or self.closed or self.process.stdin.is_closing():
            return False
        if steer_id in self.pending_steers:
            return self.pending_steers[steer_id] == text
        try:
            self.process.stdin.write(json.dumps({'steer_id': steer_id, 'steer': text}).encode() + b'\n')
        except (ConnectionError, OSError):
            return False
        self.pending_steers[steer_id] = text
        return True

    async def _start(self):
        if self.process is not None:
            return
        bin_dir = ROOT / 'node_modules/.bin'
        try:
            self.process = await asyncio.create_subprocess_exec(
                bin_dir / 'node', ROOT / 'src/pi/session-adapter.mts',
                cwd=self.runner.session_cwd or self.runner.state, env=self.env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, start_new_session=True, limit=PI_FRAME_LIMIT,
            )
            self._stderr_task = asyncio.create_task(self.process.stderr.read())
        except OSError as error:
            raise WorkerError('Cannot start the local Pi session adapter; check npm dependencies') from error

    async def run(self, prompt, on_dispatch=None, *, images=(), on_event=None):
        async with model_admission():
            self.runner.check_model_budget()
            if self.closed:
                raise WorkerError('Pi session is closed', reason='session_closed')
            with provider_request(self.runner, WorkerError):
                return await self._request(prompt, on_dispatch, images, on_event)

    async def _request(self, prompt, on_dispatch, images, on_event):
        await self._start()
        process = self.process
        try:
            clock = _clock.get() or TurnClock()
            async with asyncio.timeout(clock.timeout()) as clock.deadline:
                process.stdin.write(json.dumps({'prompt': prompt, **({'images': list(images)} if images else {})}).encode() + b'\n')
                await process.stdin.drain()
                while True:
                    line = await process.stdout.readline()
                    if not line:
                        raise WorkerError('Pi session closed before completing the request')
                    record = json.loads(line)
                    if record == {'model_turn_started': True}:
                        clock.start_turn()
                    elif record.get('ready_to_dispatch'):
                        if on_dispatch is not None:
                            on_dispatch()
                        process.stdin.write(b'{"dispatch":true}\n')
                        await process.stdin.drain()
                    elif record.get('steering_ready'):
                        self.steering_ready = True
                    elif 'steer_rejected' in record:
                        if self.pending_steers.pop(record['steer_rejected'], None) is not None:
                            if on_event is not None:
                                on_event({'type': 'steering_rejected', 'id': record['steer_rejected']})
                    elif 'event' in record:
                        event = record['event']
                        if event['type'] == 'steering_applied':
                            text = self.pending_steers.pop(event['id'], None)
                            if text is None:
                                raise WorkerError('Pi returned an unexpected steering message')
                            event['text'] = text
                        if on_event is not None:
                            on_event(event)
                    elif 'error' in record:
                        if failure := _provider_failure(record):
                            raise failure
                        if record['error'] == 'thinking_level_changed':
                            raise StateConflict(PI_THINKING_CHANGED)
                        if record['error'] == 'context_limit':
                            raise ContextLimit('Model request')
                        if record['error'] == 'output_limit':
                            raise _output_limit(record)
                        raise WorkerError(str(record['error']),
                                          **{key: record[key] for key in ('tokens', 'tokens_partial', 'token_usage') if key in record})
                    elif 'text' in record:
                        return _worker_result(record)
        except asyncio.CancelledError:
            await self.close()
            raise
        except TimeoutError as error:
            await self.close()
            raise WorkerError('Pi exceeded the per-call time limit', reason='timeout') from error
        finally:
            self.steering_ready = False
            self.pending_steers = {}

    async def close(self):
        if self.closed:
            return
        self.closed = True
        process = self.process
        if process is None:
            return
        try:
            if process.returncode is None:
                process.stdin.write(b'{"close":true}\n')
                await process.stdin.drain()
                process.stdin.close()
                await asyncio.wait_for(process.wait(), 2)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            if process.returncode is None:
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 2)
            except TimeoutError:
                if process.returncode is None:
                    os.killpg(process.pid, signal.SIGKILL)
                await process.wait()
        if self._stderr_task is not None:
            stderr_task, self._stderr_task = self._stderr_task, None
            try:
                await asyncio.wait_for(asyncio.shield(stderr_task), 2)
            except TimeoutError:
                stderr_task.cancel()
                await asyncio.gather(stderr_task, return_exceptions=True)


