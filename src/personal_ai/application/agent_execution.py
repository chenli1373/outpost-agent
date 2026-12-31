"""统一的 Outpost Agent 执行控制面。

Pi Agent Loop 负责模型推理与工具回合；本模块负责把所有调用接入
Runtime、权限、预算、幂等审计和失败生命周期。业务模块不得直接调用 PiRunner。
"""

from abc import ABC, abstractmethod
import asyncio
import json
from hashlib import sha256
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Any
from enum import StrEnum
import logging

logger = logging.getLogger(__name__)

from ..adapters.pi.model import PiModelAdapter
from ..adapters.pi.admission import model_lane
from ..adapters.pi.runner import PiRunner, WorkerError, WorkRoute
from ..capabilities.network import DEEPSEEK_SEARCH_TOOL, WEB_FETCH_TOOL
from ..capabilities.registry import ToolRegistry
from ..domain.session import ImageAttachment, Message
from ..domain.usage import TokenUsage
from ..persistence.database import Store
from ..persistence.repositories.runtime import RuntimeStore
from ..policy.permissions import PermissionBroker
from ..policy.tool_review import PolicyReview, RUNTIME_SHELL_COMMANDS
from ..runtime.context import ContextBudget, ContextLimit
from ..runtime.engine import AgentLoop
from ..runtime.hooks import RuntimeHooks
from ..observability.trace_context import current_trace_id, TraceStore


class AgentRole(StrEnum):
    """稳定的逻辑 Agent 身份；共享执行基础设施，不共享默认上下文。"""

    MAIN = "main"
    WORKER = "worker"
    COMPANION = "companion"


@dataclass(frozen=True)
class AgentProfile:
    name: str
    role: AgentRole = AgentRole.MAIN
    context_scope: str = "main"
    tools: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    side_effect: str = "none"
    approval: str = "automatic_if_authorized"

    def __post_init__(self):
        if not self.name or not self.context_scope:
            raise ValueError('Agent profile requires name and context scope')
        if self.role == AgentRole.COMPANION and self.context_scope not in {'companion', 'shared-preferences'}:
            raise ValueError('Companion agent cannot use a work or main context scope')
        if self.role == AgentRole.COMPANION and set(self.tools) - {'web_search', 'web_fetch'}:
            raise ValueError('Companion agent tool allowlist contains a non-public tool')


@dataclass(frozen=True)
class AgentRequest:
    profile: AgentProfile
    prompt: str
    model: str
    kind: str
    owner: str
    attempt: int
    arm: str = ""
    stage: str = ""
    context_budget: ContextBudget | None = None
    network_consent: Any = None
    dispatch_budget: Any = None
    automatic: bool = False
    images: tuple[ImageAttachment, ...] = ()
    work_routing: bool = False
    work_input_chars: int = 0
    work_discussion: bool = False
    client_controls: tuple[str, ...] = ()


@dataclass(frozen=True)
class AgentResult:
    text: str
    model_call_id: int | None = None
    delegation: WorkRoute | None = None
    tool_events: tuple[dict, ...] = ()
    tokens: int | None = None
    tokens_partial: bool = False
    token_usage: TokenUsage | None = None
    context_view: dict | None = None


def _context_snapshot(runtime, task, call, budget, usage):
    """只保留实际装配的计量；多次供应商请求的汇总不能作为最后一次输入。"""
    view = runtime.latest_pi_context_view(task, call['id'])
    if not view or view.get('blocked_reason'):
        return None
    with runtime.store.session() as db:
        count = db.execute("""SELECT count(*) FROM runtime_events
            WHERE task_id=? AND type='pi_context_view'""", (task,)).fetchone()[0]
    fields = ('input', 'cache_read', 'cache_write')
    used = None
    if count == 1 and usage and not call.get('tokens_partial') and all(
            getattr(usage, key) is not None and key not in usage.partial_fields for key in fields):
        used = sum(getattr(usage, key) for key in fields)
    sizes = {k: v for k, v in (view.get('components') or {}).items()
             if k.endswith('_bytes') and type(v) is int and v >= 0}
    return dict(observed_at=view['observed_at'], capacity=budget.context_window,
                input_tokens=used, utf8_bytes=view['utf8_bytes'], components=sizes)


async def agent_budget(runner: PiRunner, constraint: ContextBudget | None = None) -> ContextBudget:
    """模型窗口不能被模块扩大，模块的更严限制也不能被模型覆盖。"""
    actual = await runner.budget()
    if constraint is None:
        return actual
    return ContextBudget(min(actual.context_window, constraint.context_window),
                         max(actual.output_reserve, constraint.output_reserve), actual.thinking_level)


class IsolatedReplay(ABC):
    """在冻结的工作区中自行绑定 Runtime，由执行服务统一授权、计费和收集工具记录。"""
    tool_trace: list[dict]

    @abstractmethod
    async def run(self, prompt, on_dispatch, *, on_event): ...


class AgentExecutionService:
    """唯一的应用层模型执行入口。"""

    def __init__(self, store):
        self.store = store

    @staticmethod
    def adapter(runner, **options):
        return PiModelAdapter(runner, **options)

    @staticmethod
    async def run_session(adapter, runtime, task_id, session_id, **controls):
        loop = AgentLoop(adapter, runtime, **controls)
        return await loop.run(task_id, session_id, append_prompt=False)

    @staticmethod
    async def compact(adapter, runtime, hooks, *args):
        return await AgentLoop(adapter, runtime, hooks=hooks).summarize_context(*args)

    @staticmethod
    async def replay(adapter, runtime, registry, task, session, messages, hooks):
        loop = AgentLoop(adapter, runtime, registry=registry, hooks=hooks, max_turns=1)
        execution = await loop.turn_runner.run(task, session, 1, messages)
        return execution.turn

    async def _turn(self, request, runner, dispatch, foreground, gateway, on_event, runtime, events):
        budget = request.context_budget or await runner.budget()
        hooks = foreground.hooks if foreground else RuntimeHooks()
        registry = ToolRegistry(())
        permission = policy = None
        if foreground:
            if request.profile.side_effect != 'controlled' or request.profile.approval != 'policy_required':
                raise ValueError('工具回合必须经过策略审核')
            root = runner.session_cwd.resolve(strict=True) if runner.session_cwd else None
            policy = PolicyReview()
            permission = PermissionBroker()
            capabilities = set(request.profile.capabilities) - {'network.read'}
            if request.network_consent and 'network.read' in request.profile.capabilities:
                permission.network_review = request.network_consent.review
            if root is None:
                capabilities -= {'document.read', 'shell.command'}
            permission.authorize(capabilities,
                                 expires_at=datetime.now(timezone.utc) + timedelta(minutes=10))
            if root is not None:
                permission.read_roots = frozenset({str(root)})
                private = (root / '.git', root / '.env', root / '.personal-ai', root / '.acceptance')
                policy = PolicyReview(allowed_roots=(root,), writable_roots=(), protected_roots=private,
                                      private_roots=private, allowed_commands=RUNTIME_SHELL_COMMANDS)
            if gateway is None and foreground.gateway_factory:
                gateway = foreground.gateway_factory()
            if request.profile.role == AgentRole.COMPANION and request.profile.tools:
                gateway = request.network_consent.bind(gateway)
            bindings = (*ToolRegistry().list(), DEEPSEEK_SEARCH_TOOL, WEB_FETCH_TOOL)
            registry = ToolRegistry(tool for tool in bindings if tool.pi_name in request.profile.tools
                                    and (root is not None or tool.pi_name not in {'read', 'bash'}))
        # Runtime 会将异常归类为回合失败；本地授权拒绝需要原样返回给控制面。
        denied = None

        def admit(_):
            nonlocal denied
            try:
                dispatch()
            except Exception as error:
                denied = error
                raise

        adapter = self.adapter(runner, registry=registry, supports_tools=bool(foreground),
                                 work_routing=request.work_routing, client_controls=request.client_controls,
                                 work_discussion=request.work_discussion, authorize_dispatch=admit)
        adapter.work_input_chars = request.work_input_chars
        adapter.progress = on_event
        limit = 12 if foreground else 0
        task = runtime.create_task(request.profile.name, mode='interactive', agent_role=request.profile.role.value,
            model_call_limit=1,
            tool_call_limit=limit, tool_proposal_limit=limit, context_chars_limit=None,
            model_selection={'model': request.model, 'context_window': budget.context_window,
                             'max_output_tokens': budget.output_reserve}, notify_completion=False,
            session_name='ephemeral-model-turn')
        session = None
        try:
            session = runtime.create_session(task)
            if permission:
                runtime.set_permission(task, permission)
            adapter.bind_runtime(task_id=task, session_id=session, runtime=runtime, gateway=gateway,
                                 policy=policy, permission=permission)
            adapter.bind_tool_hooks(hooks)
            runtime.append_message(session, Message('user', request.prompt, images=request.images))
            runtime.event(task, session, 'user_message', {'chars': len(request.prompt)})
            result = await self.run_session(adapter, runtime, task, session, registry=registry,
                                            permission=permission, max_turns=1, hooks=hooks)
            if denied is not None:
                raise denied
            calls = runtime.model_calls(task)
            call = calls[-1] if calls else {}
            usage = call.get('token_usage')
            stats = dict(tokens=call.get('tokens'), tokens_partial=bool(call.get('tokens_partial')),
                         token_usage=TokenUsage.model_validate(usage) if usage is not None else None)
            if result.status == 'context_limit' and result.reason != 'provider_context_limit':
                raise ContextLimit(request.stage)
            if result.status != 'completed' or not result.text:
                reason = {'model_timeout': 'timeout', 'model_worker_failed': 'failed'}.get(result.reason, result.reason)
                raise WorkerError('模型回合未完成', reason=reason or result.status, **stats)
            if request.kind == 'main_conversation' and call:
                try:
                    stats['context_view'] = _context_snapshot(runtime, task, call, budget, stats['token_usage'])
                except Exception:
                    logger.exception('failed to project conversation context metrics')
            return AgentResult(text=result.text, delegation=adapter.last_delegation, **stats)
        finally:
            try:
                await adapter.close()
            finally:
                receipts = {}
                for message in runtime.messages(session) if session is not None else ():
                    if message.role == 'tool':
                        payload = json.loads(message.content)
                        receipts[message.tool_call_id] = dict(payload.get('evidence', {}),
                            result_digest=sha256(payload.get('summary', '').encode()).hexdigest())
                for row in runtime.tool_calls(task):
                    event = {key: row[key] for key in ('call_id', 'tool', 'status', 'reason', 'arguments_digest')}
                    events.append(dict(event, evidence=receipts.get(row['call_id'])))

    async def execute(self, request: AgentRequest, runner, *, authorize,
                      authorize_in_transaction=None, validate_result=None,
                      save_result=None, save_cancelled=None, on_event=None, foreground=None, gateway=None) -> AgentResult:
        events = []
        if request.profile.role == AgentRole.COMPANION:
            if request.work_routing or request.client_controls or request.images or runner.session_cwd is not None:
                raise ValueError('Companion agent cannot access work context or controls')
            from .companion_network import CompanionNetwork
            consent = request.network_consent
            if request.profile.tools and not (
                    isinstance(consent, CompanionNetwork) and consent.records.store is self.store
                    and consent.generation == request.owner and consent.automatic == request.automatic
                    and request.profile.tools == consent.tools and request.profile.capabilities == ('network.read',)):
                raise ValueError('Companion agent requires a matching public request')
        if request.profile.role == AgentRole.WORKER and request.context_budget is None:
            # Worker budgets are normally supplied by Runtime; make the invariant explicit.
            raise ValueError('Worker agent requires a Runtime context budget')
        call_id = started = None
        reason, tokens, tokens_partial = 'failed', None, False
        token_usage = context_view = None

        def dispatch():
            nonlocal call_id, started
            if call_id is not None:
                raise WorkerError('本次模型回合已派发，不能重复提交。', reason='duplicate_dispatch')
            authorize()
            started = monotonic()
            call_id = self.store.start_call(
                request.kind, request.owner, request.attempt, request.arm, request.model,
                request.stage, budget=request.dispatch_budget, automatic=request.automatic,
                authorize=authorize_in_transaction,
            )

        trace_id = current_trace_id()
        trace_store = TraceStore(self.store) if trace_id else None

        def observe(event):
            if trace_store is not None:
                try:
                    trace_store.record_progress_event(trace_id, event)
                except Exception:
                    # Observability must not turn a successful Agent Loop into
                    # a failed user request. The execution audit remains the
                    # source of truth if Trace storage is temporarily unavailable.
                    logger.exception('failed to record agent loop trace event')
            if on_event is not None:
                on_event(event)

        try:
            if isinstance(runner, IsolatedReplay):
                if request.kind != 'evaluation' or foreground or request.images or request.work_routing:
                    raise ValueError('冻结回放只允许独立评估')
                try:
                    result = await runner.run(request.prompt, on_dispatch=dispatch, on_event=observe)
                finally:
                    for row in runner.tool_trace:
                        events.append({key: row.get(key) for key in ('call_id', 'tool', 'status', 'reason', 'arguments_digest')}
                                      | {'evidence': row.get('evidence')})
            elif isinstance(runner, PiRunner):
                if request.kind == 'approval_review':
                    lane = model_lane('approval')
                elif (request.kind == 'main_conversation' and not request.automatic
                      and request.profile.role in (AgentRole.MAIN, AgentRole.COMPANION)):
                    lane = model_lane(request.profile.role.value)
                else:
                    lane = model_lane('background', priority=-int(request.automatic))
                with lane, TemporaryDirectory(prefix='outpost-turn-') as directory:
                    runtime = RuntimeStore(Store(Path(directory) / 'turn.sqlite3'))
                    result = await self._turn(request, runner, dispatch, foreground, gateway, observe, runtime, events)
                    context_view = result.context_view
            else:
                raise TypeError('AgentExecutionService requires a native PiRunner or isolated replay')
            if call_id is None:
                raise WorkerError('未取得模型派发回执。', reason='dispatch_missing')
            text, tokens = result.text, result.tokens
            tokens_partial, token_usage = result.tokens_partial, result.token_usage
            if validate_result is not None:
                validate_result()
            reason = 'completed'
            return AgentResult(text=text, model_call_id=call_id, tool_events=tuple(events), delegation=result.delegation, tokens=tokens,
                               tokens_partial=tokens_partial, token_usage=token_usage)
        except asyncio.CancelledError:
            reason = 'cancelled'
            raise
        except WorkerError as error:
            reason = error.reason
            tokens, tokens_partial = error.tokens, error.tokens_partial
            token_usage = error.token_usage
            raise
        finally:
            if call_id is not None:
                def persist(db):
                    if context_view and reason == 'completed':
                        db.execute('UPDATE model_calls SET context_view=? WHERE id=?',
                                   (json.dumps(context_view), call_id))
                    db.executemany("""INSERT INTO agent_tool_audit
                        (model_call_id,call_id,tool,status,reason,arguments_digest,evidence)
                        VALUES (:model_call_id,:call_id,:tool,:status,:reason,:arguments_digest,:evidence)""",
                        (dict(event, model_call_id=call_id, evidence=json.dumps(event['evidence']) if event['evidence'] else None) for event in events))
                    if reason == 'completed' and save_result is not None:
                        save_result(db, text)
                    elif reason == 'cancelled' and save_cancelled is not None:
                        save_cancelled(db)
                self.store.finish_call(
                    call_id, reason, tokens, round(monotonic() - started, 3),
                    tokens_partial=tokens_partial, token_usage=token_usage, save_result=persist,
                )


async def execute_agent(store, runner, prompt, *, kind, owner, attempt, arm='', model, stage, authorize,
                        dispatch_budget=None, automatic=False, save_result=None, save_cancelled=None, images=(),
                        authorize_in_transaction=None, validate_result=None, delegation_routes=None, work_discussion=False, work_input_chars=0, foreground=None, gateway=None, on_event=None, client_controls=(), context_budget=None, network_consent=None, profile=None):
    """统一执行入口；业务层只拿正文，生命周期由 AgentExecutionService 管理。"""
    if profile is None:
        profile = (AgentProfile(
                    name=kind, role=AgentRole.MAIN, context_scope='main',
                    # Workspace conversations expose the same native Pi capability set as
                    # Runtime tasks.  PolicyReview/PermissionBroker still gate every
                    # side effect; omitting edit/write here silently made the main
                    # conversation unable to use the already-implemented file tools.
                    tools=('read', 'edit', 'write', 'bash', 'web_fetch', 'web_search'),
                    capabilities=('document.read', 'artifact.edit', 'artifact.write',
                                  'shell.command', 'network.read'),
                    side_effect='controlled', approval='policy_required') if foreground else AgentProfile(name=kind, role=AgentRole.MAIN, context_scope='main'))
    elif profile.tools and foreground is None:
        raise ValueError('tool-enabled agent profiles require a foreground runtime')
    request = AgentRequest(
        profile=profile, prompt=prompt, model=model, kind=kind, owner=owner, attempt=attempt,
        context_budget=context_budget, network_consent=network_consent,
        arm=arm, stage=stage, dispatch_budget=dispatch_budget, automatic=automatic,
        images=tuple(images), work_routing=delegation_routes is not None, client_controls=client_controls,
        work_input_chars=work_input_chars, work_discussion=work_discussion,
    )
    result = await AgentExecutionService(store).execute(
        request, runner, authorize=authorize, authorize_in_transaction=authorize_in_transaction,
        validate_result=validate_result, save_result=save_result, save_cancelled=save_cancelled,
        on_event=on_event, foreground=foreground, gateway=gateway,
    )
    if network_consent and network_consent.executed:
        network_consent.receipt = next((row for row in result.tool_events if row['tool'] in {'web_fetch', 'web_search'}
                                        and row['status'] != 'denied'), None)
    if delegation_routes is not None and result.delegation is not None:
        delegation_routes.append(result.delegation)
    return result.text
