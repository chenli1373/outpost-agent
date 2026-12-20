"""统一的 Outpost Agent 执行控制面。

Pi Agent Loop 负责模型推理与工具回合；本模块负责把所有调用接入
Runtime、权限、预算、幂等审计和失败生命周期。业务模块不得直接调用 PiRunner。
"""

import asyncio
from time import monotonic
from dataclasses import dataclass, field
from typing import Any

from ..adapters.pi.runner import PiRunner, WorkerError
from ..adapters.pi.agent_loop import run_single_turn


@dataclass(frozen=True)
class AgentProfile:
    name: str
    tools: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    side_effect: str = "none"
    approval: str = "automatic_if_authorized"
    persistent_runtime: bool = False
    output_schema: str | None = None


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
    dispatch_budget: Any = None
    automatic: bool = False
    images: tuple[Any, ...] = ()
    extra_env: dict[str, str] = field(default_factory=dict)
    delegation_routes: list | None = None


@dataclass(frozen=True)
class AgentResult:
    text: str
    model_call_id: str | None = None
    tokens: int | None = None
    tokens_partial: bool = False
    token_usage: Any = None


class AgentExecutionService:
    """唯一的应用层模型执行入口。"""

    def __init__(self, store):
        self.store = store

    async def execute(self, request: AgentRequest, runner, *, authorize,
                      authorize_in_transaction=None, validate_result=None,
                      save_result=None, save_cancelled=None, on_event=None) -> AgentResult:
        call_id = started = None
        reason, tokens, tokens_partial = 'failed', None, False
        token_usage = None

        def dispatch():
            nonlocal call_id, started
            authorize()
            started = monotonic()
            call_id = self.store.start_call(
                request.kind, request.owner, request.attempt, request.arm, request.model,
                request.stage, budget=request.dispatch_budget, automatic=request.automatic,
                authorize=authorize_in_transaction,
            )

        try:
            if isinstance(runner, PiRunner):
                # 无工具的结构化调用也必须通过统一 AgentLoop；有工具/图像/交接的
                # 回合使用同一个 Pi 原生执行封装，并共享 Runtime 审计。
                if request.delegation_routes is None and not request.images and not request.extra_env:
                    dispatch()
                    text, tokens, tokens_partial, token_usage = await run_single_turn(
                        store=self.store, runner=runner, prompt=request.prompt, model=request.model)
                else:
                    options = {'images': request.images} if request.images else {}
                    environment = dict(request.extra_env)
                    if request.delegation_routes is not None:
                        environment['PERSONAL_AI_WORK_ROUTING'] = '1'
                    result = await runner.run(
                        request.prompt, dispatch, extra_env=environment or None,
                        on_event=on_event, **options)
                    if request.delegation_routes is not None and result.delegation is not None:
                        request.delegation_routes.append(result.delegation)
                    text = result.text
                    tokens, tokens_partial = result.tokens, result.tokens_partial
                    token_usage = result.token_usage
            else:
                raise TypeError('AgentExecutionService requires a native PiRunner')
            if validate_result is not None:
                validate_result()
            reason = 'completed'
            return AgentResult(text=text, model_call_id=call_id, tokens=tokens,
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
                persist = None
                if reason == 'completed' and save_result is not None:
                    persist = lambda db: save_result(db, text)
                elif reason == 'cancelled':
                    persist = save_cancelled
                self.store.finish_call(
                    call_id, reason, tokens, round(monotonic() - started, 3),
                    tokens_partial=tokens_partial, token_usage=token_usage, save_result=persist,
                )


async def execute_agent(store, runner, prompt, *, kind, owner, attempt, arm='', model, stage, authorize,
                        dispatch_budget=None, automatic=False, save_result=None, save_cancelled=None, images=(),
                        authorize_in_transaction=None, validate_result=None, delegation_routes=None, extra_env=None, on_event=None):
    """统一执行入口；业务层只拿正文，生命周期由 AgentExecutionService 管理。"""
    profile = AgentProfile(name=kind, persistent_runtime=dispatch_budget is not None)
    request = AgentRequest(
        profile=profile, prompt=prompt, model=model, kind=kind, owner=owner, attempt=attempt,
        arm=arm, stage=stage, dispatch_budget=dispatch_budget, automatic=automatic,
        images=tuple(images), extra_env=dict(extra_env or {}), delegation_routes=delegation_routes,
    )
    result = await AgentExecutionService(store).execute(
        request, runner, authorize=authorize, authorize_in_transaction=authorize_in_transaction,
        validate_result=validate_result, save_result=save_result, save_cancelled=save_cancelled,
        on_event=on_event,
    )
    return result.text
