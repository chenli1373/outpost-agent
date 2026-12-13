from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from .usage import TokenUsage


CORRECTABLE_READ_ERRORS = frozenset({
    'read_path_not_found', 'read_target_is_directory', 'read_target_not_regular_file', 'read_path_unresolvable',
})


TRANSIENT_PROVIDER_ERRORS = frozenset({
    'provider_http_429', 'provider_http_500', 'provider_http_502', 'provider_http_503',
    'provider_http_504', 'provider_http_529', 'provider_connection', 'provider_timeout', 'provider_overloaded',
})


def is_completed_read_error(tool, status, reason):
    """明确完成的只读错误可进入结果审查；不代表任务已恢复或通过。"""
    return tool == 'read' and status == 'failed' and reason == 'tool_execution_failed'


class ModelDispatchBlocked(RuntimeError):
    """A model request was denied before dispatch."""

    def __init__(self, reason='skill_dependencies'):
        super().__init__(reason)
        self.reason = reason


class ModelProviderError(RuntimeError):
    def __init__(self, reason, *, message=None, tokens=None, tokens_partial=False, token_usage=None,
                 can_compact_context=False):
        super().__init__(reason if message is None else message)
        self.reason = reason
        self.tokens = tokens
        self.tokens_partial = tokens_partial
        self.token_usage = token_usage
        self.can_compact_context = can_compact_context


class ModelAuthenticationError(ModelProviderError):
    """The model provider rejected the configured credentials."""

    reason = 'provider_authentication'

    def __init__(self, message='', **usage):
        super().__init__(self.reason, message=message, **usage)


class ModelTimeout(ModelProviderError):
    """The model adapter exceeded its turn deadline."""

    reason = 'model_timeout'

    def __init__(self, message='', **usage):
        super().__init__(self.reason, message=message, **usage)


PI_LOCAL_FAILURE_REASONS = frozenset({'pi_settings', 'session_closed', 'model_worker_failed'})

NON_PATCHABLE_RUNTIME_REASONS = PI_LOCAL_FAILURE_REASONS | frozenset({
    'model_timeout', 'provider_authentication', 'provider_connection', 'provider_timeout',
    'provider_quota_exhausted', 'provider_overloaded',
    'provider_protocol', 'provider_error', 'provider_context_limit', 'output_limit', 'context_limit',
    'context_compaction_blocked', 'max_turns',
    'cancelled', 'tool_result_missing', 'service_stopped', 'reply_commit_failed', 'script_environment_unavailable',
})


def is_non_patchable_runtime_reason(reason):
    return reason in NON_PATCHABLE_RUNTIME_REASONS or (
        isinstance(reason, str) and reason.startswith('provider_http_')
    )


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ModelTurn:
    text: str | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    stop_reason: str = 'stop'
    tokens: int | None = None
    tokens_partial: bool = False
    token_usage: TokenUsage | None = None


@dataclass(frozen=True)
class ToolResult:
    status: Literal['ok', 'partial', 'denied', 'timeout', 'failed', 'unknown', 'cancelled']
    summary: str
    data: Any = None
    raw_ref: str | None = None
    retryable: bool = False
    side_effect: Literal['none', 'process', 'filesystem', 'external', 'unknown'] = 'none'


class ModelAdapter(Protocol):
    async def send(self, messages: list[Any], tools: tuple[Any, ...]) -> ModelTurn:
        """Return one model turn; the runtime owns the next-turn decision."""


class ToolGateway(Protocol):
    async def execute(self, call: ToolCall, binding: Any) -> ToolResult:
        """Review and execute one already-registered capability."""
