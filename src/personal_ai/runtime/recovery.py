"""Recovery planning for persisted Runtime tasks."""

from dataclasses import dataclass


@dataclass(frozen=True)
class RecoveryPlan:
    task_id: int
    session_id: int
    status: str
    permission: object


class RuntimeRecovery:
    def __init__(self, runtime):
        self.runtime = runtime

    def prepare(self, task_id):
        task = self.runtime.task(task_id)
        if task['status'] not in {'running', 'paused'}:
            return None
        session = self.runtime.latest_session(task_id)
        if self.runtime.reconcile_interrupted_session(task_id, session['id']):
            return RecoveryPlan(task_id, session['id'], 'awaiting_user', None)
        if not any(message.role == 'user' for message in self.runtime.messages(session['id'])):
            return None
        return RecoveryPlan(
            task_id=task_id,
            session_id=session['id'],
            status=task['status'],
            permission=self.runtime.permission_broker(task_id),
        )


__all__ = ['RecoveryPlan', 'RuntimeRecovery']
