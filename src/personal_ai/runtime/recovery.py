"""Recovery planning for persisted Runtime tasks."""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class RecoveryPlan:
    task_id: int
    session_id: int
    status: str
    permission: object
    version: tuple | None = field(repr=False)


class RuntimeRecovery:
    def __init__(self, runtime):
        self.runtime = runtime

    def prepare(self, task_id):
        snapshot = self.runtime.prepare_recovery(task_id)
        return RecoveryPlan(task_id, *snapshot) if snapshot else None


__all__ = ['RecoveryPlan', 'RuntimeRecovery']
