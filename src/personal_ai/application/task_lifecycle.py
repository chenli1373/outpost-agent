"""统一任务控制入口。恢复已有执行和继续已暂停的执行是两个独立动作。"""

from ..persistence.database import StateConflict
from .harness_repair import check_applied_runtime_source
from .runtime_replay import check_replay_constraints, paused_replay, replay_followups


class TaskLifecycle:
    def __init__(self, get_store, service, *, validate_model, monitor_replay):
        self.get_store = get_store
        self.service = service
        self.validate_model = validate_model
        self.monitor_replay = monitor_replay

    async def startup(self, discovery):
        """启动时先核对中断记录，只自动接管原本允许后台执行的任务。"""
        runtime = self.service.runtime
        runtime.reconcile_startup_calls()
        for task_id in discovery.queued_tasks():
            try:
                await self.service.resume_persisted(task_id, validate_model=self.validate_model)
            except StateConflict:
                runtime.event(task_id, None, 'discovery_queue_blocked', {'reason': 'model_configuration_changed'})
        await self.service.recover_background_projects(validate_model=self.validate_model)

    async def pause(self, task_id):
        if not await self.service.pause(task_id):
            raise StateConflict('Runtime task cannot be paused in its current state')
        return self.service.status(task_id)

    async def cancel(self, task_id):
        if not await self.service.cancel(task_id):
            raise StateConflict('Runtime task cannot be cancelled in its current state')
        return self.service.status(task_id)

    async def interrupt(self, task_id, *, compaction=False, steer_id=None):
        if compaction:
            if not await self.service.interrupt(task_id, compaction=True):
                raise StateConflict('当前没有运行中的手动摘要')
            return {'interrupt_requested': True}
        if not await self.service.interrupt(task_id) and steer_id is None:
            raise StateConflict('当前没有运行中的交互轮')
        task = self.service.status(task_id)
        if steer_id is not None:
            task['steering_applied'] = self.service.runtime.steering_applied(task_id, steer_id)
        return task

    async def recover(self, task_id):
        replay = paused_replay(self.get_store(), self.service, task_id)
        if replay:
            detail, handle = replay
            followups = replay_followups(self.get_store(), self.service, detail, resuming=False)
        options = {'validate_model': self.validate_model} if self.validate_model else {}
        if not await self.service.resume_persisted(task_id, **options):
            raise StateConflict('Runtime task cannot be recovered in its current state')
        if replay:
            selection = detail['history'][-1]['model_selection'] if followups else None
            self.monitor_replay(detail['id'], handle, followups=followups, model_selection=selection)
        return self.service.status(task_id)

    async def resume(self, task_id):
        if self.validate_model:
            self.validate_model(task_id)
        if replay := paused_replay(self.get_store(), self.service, task_id):
            detail, _ = replay
            followups = replay_followups(self.get_store(), self.service, detail, resuming=True)
            applied = next(entry for entry in reversed(detail['history']) if entry.get('stage') == 'applied')
            check_applied_runtime_source(detail, applied)
            check_replay_constraints(self.get_store(), self.service, detail['trigger'],
                                     input_turn=1 if followups else None, followups=followups)
        if not await self.service.resume(task_id):
            raise StateConflict('Runtime task cannot be resumed in its current state')
        return self.service.status(task_id)
