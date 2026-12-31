"""Bounded advice for the current Pi turn; never grants or executes a tool."""
from dataclasses import dataclass, field
from enum import Enum
from pathlib import PurePosixPath

from .calls import CORRECTABLE_READ_ERRORS, TRANSIENT_PROVIDER_ERRORS


class Recovery(str, Enum):
    CORRECT = 'correct'
    REPLAN = 'replan'
    ASK = 'ask'
    BACKOFF = 'backoff'
    VERIFY = 'verify'
    STOP = 'stop'


def recovery_for(tool, reason):
    if tool == 'provider' and reason in TRANSIENT_PROVIDER_ERRORS:
        return Recovery.BACKOFF
    if tool == 'read' and reason in CORRECTABLE_READ_ERRORS:
        return Recovery.CORRECT
    return Recovery.STOP


@dataclass
class Corrections:
    """Count retries, not files in a successful batch. Never replay a side effect."""
    rejected: set[str] = field(default_factory=set)
    pending: set[str] = field(default_factory=set)
    failures: int = 0
    last_round: int | None = None

    def reject(self, key, round_id):
        if self.last_round != round_id:
            self.pending.clear()
            self.failures += 1
            self.last_round = round_id
        repeated = key in self.rejected
        self.rejected.add(key)
        if self.failures > 3:
            return Recovery.STOP
        if self.failures >= 3:
            return Recovery.ASK
        return Recovery.REPLAN if repeated else Recovery.CORRECT

    def dispatched(self, call_id, round_id):
        if self.failures and self.last_round != round_id:
            self.pending.add(call_id)

    def finished(self, call_id, verified_path):
        if call_id not in self.pending:
            return False
        self.pending.remove(call_id)
        if not verified_path or verified_path not in self.rejected:
            return False
        self.rejected.remove(verified_path)
        if self.rejected:
            return False
        self.pending.clear()
        self.failures = 0
        self.last_round = None
        return True

    def sibling(self, verified_path):
        # A different file may be a fallback, but is not proof that the original was read.
        return any(PurePosixPath(path).parent == PurePosixPath(verified_path).parent
                   for path in self.rejected)


@dataclass(frozen=True)
class ToolFailure:
    tool: str
    digest: str
    status: str
    reason: str
    side_effect: str = 'none'
    retryable: bool = False

    @property
    def action(self):
        if self.status == 'unknown' or (self.status == 'timeout' and self.side_effect != 'none'):
            return Recovery.VERIFY
        if self.status == 'invalid':  # rejected by schema or deterministic preflight, not by permission
            return Recovery.CORRECT
        if self.status == 'partial' or self.reason in {'web_http_404', 'web_multiple_errors'}:
            return Recovery.REPLAN
        if self.status in {'failed', 'timeout'}:
            if self.side_effect == 'none' and (self.retryable or self.status == 'timeout'):
                return Recovery.BACKOFF
            return Recovery.REPLAN
        return Recovery.STOP


ADVICE = {
    Recovery.CORRECT: '参数未通过检查，工具未执行。根据工具定义和当前材料修正参数，不要放宽范围。',
    Recovery.REPLAN: '不要原样重试。根据实际错误核对已有结果，保留成功项，只对缺项换用已获准的方法。',
    Recovery.BACKOFF: '只读请求暂时失败。仍需要时可在剩余额度内重新提议一次，系统会重新审查。',
    Recovery.VERIFY: '操作结果不确定，先核对副作用，不得重复执行。',
    Recovery.ASK: '停止重复尝试。确需用户补充时按提问协议说明缺项，否则报告失败原因和已有成果。',
    Recovery.STOP: '已停止重复尝试，说明未完成的部分及原因，不得报告成功。',
}


@dataclass
class ToolRecovery:
    """Bound corrective proposals per tool and round. Never dispatch a call here."""
    rounds: dict[str, set[int]] = field(default_factory=dict)
    blocked: set[tuple[str, str]] = field(default_factory=set)
    retry: set[tuple[str, str]] = field(default_factory=set)
    feedback: dict[Recovery, None] = field(default_factory=dict)

    def failed(self, failure: ToolFailure, round_id: int):
        key = failure.tool, failure.digest
        rounds = self.rounds.setdefault(failure.tool, set())
        rounds.add(round_id)
        action = failure.action
        if action not in (Recovery.STOP, Recovery.VERIFY):
            if len(rounds) >= 4:
                action = Recovery.STOP
            elif len(rounds) == 3:
                action = Recovery.ASK
            elif key in self.blocked or key in self.retry:
                action = Recovery.REPLAN
        if action == Recovery.BACKOFF:
            self.retry.add(key)
        else:
            self.blocked.add(key)
        self.feedback[action] = None
        return action

    def admit(self, tool, digest):
        key = tool, digest
        if key in self.blocked or len(self.rounds.get(tool, ())) >= 3:
            return Recovery.STOP
        if key in self.retry:
            self.retry.remove(key)
            self.blocked.add(key)  # reserve before yielding; concurrent duplicates cannot both retry
            return Recovery.BACKOFF
        return None

    def succeeded(self, tool, digest):
        self.retry.discard((tool, digest))
        self.blocked.discard((tool, digest))

    def take_notice(self):
        # Do not interpolate model input, external tool names, or raw diagnostics into system text.
        actions = tuple(self.feedback)
        self.feedback.clear()
        return ''.join(ADVICE[action] for action in actions)
