"""Bounded advice for the current Pi turn; never grants or executes a tool."""
from dataclasses import dataclass, field
from enum import Enum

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

    def finished(self, call_id, success):
        if call_id not in self.pending:
            return False
        self.pending.remove(call_id)
        if not success:
            return False
        self.pending.clear()
        self.failures = 0
        self.last_round = None
        self.rejected.clear()
        return True
