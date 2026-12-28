"""Per-call approval routing. No grant lives in the audit trail."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Callable


@dataclass
class Review:
    layer: int = 1
    reason: str = 'guard'
    risk: str = 'unknown'
    # This guard is checked again after the Pi bridge wakes up, before dispatch.
    recheck: Callable[[], bool] | None = None

    def operation(self, tool):
        self.layer = 2
        self.reason = 'authorized_scope'
        self.risk = {'read': 'R1', 'skill': 'R1', 'write': 'R1', 'edit': 'R2',
                     'bash': 'R2', 'project_check': 'R2', 'web_fetch': 'R2', 'web_search': 'R2'}.get(tool, 'unknown')

    def details(self, status, reason):
        if reason == 'overwrite_requires_explicit_authorization':
            return {'layer': 4, 'risk': 'R3', 'outcome': 'ask', 'reason': 'overwrite'}
        if reason in ('tool_budget_exhausted', 'tool_proposal_limit', 'tool_replay_blocked',
                      'permission_expired', 'project_trust_revoked', 'protected_project_path', 'protected_path',
                      'project_check_grant_inactive', 'approval_invalidated', 'tool_gateway_missing',
                      'path_outside_trusted_project', 'path_outside_authorized_files',
                      'path_outside_authorized_write_roots', 'project_schedule_read_only'):
            return {'layer': 1, 'risk': self.risk, 'outcome': 'deny', 'reason': reason}
        return {'layer': self.layer, 'risk': self.risk,
                'outcome': 'allow' if status == 'dispatched' else 'deny',
                'reason': self.reason if self.layer >= 3 or self.reason in ('approval_manipulation', 'once_consumed', 'prior_denial') or not reason else 'rule_denied'}


# The bridge runs the approval callback in a child asyncio task. Keep concurrent
# calls isolated while allowing that callback to report its decision to its parent.
_current = ContextVar('tool_review', default=None)


@contextmanager
def reviewing():
    review = Review()
    token = _current.set(review)
    try:
        yield review
    finally:
        _current.reset(token)


def decision(layer, reason, *, recheck=None):
    if review := _current.get():
        review.layer = layer
        review.reason = reason
        review.recheck = recheck


def current_review():
    return _current.get()
