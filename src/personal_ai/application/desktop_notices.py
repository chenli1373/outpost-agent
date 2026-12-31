"""从已提交的执行结果派发桌面通知；不负责运行或重试任务。"""
from ..persistence.repositories.desktop_outbox import DesktopOutbox
from ..persistence.repositories.work_notices import delivery_mode


def dispatch_desktop(outbox, desktop, send):
    # 用户关闭通知是明确选择，不能当作桌面暂不可用，在下次启动时补发。
    outbox.dispatch(send if desktop and desktop.available else None, enabled=getattr(desktop, 'enabled', True))


def track_banner(job, ack):
    def completed(result):
        if result.cancelled() or result.exception() is not None:
            ack('unknown')
        else:
            shown = result.result()
            ack('suppressed' if shown is None else 'shown' if shown else 'failed')
    if job is None:
        ack('unknown')
    else:
        job.add_done_callback(completed)
    return True


class RuntimeNotices:
    def __init__(self, runtime, desktop):
        self.runtime = runtime
        self.desktop = desktop
        self.outbox = DesktopOutbox(runtime.store, 'runtime', self._prepare, self._project)

    def dispatch(self):
        dispatch_desktop(self.outbox, self.desktop, self._send)

    def _send(self, event, ack):
        return track_banner(self.desktop.finished(event), ack)

    def _prepare(self, db, ref, now, attempt):
        if delivery_mode(db) != 'system':
            return None
        task = ref['task_id']
        current = db.execute('''SELECT 1 FROM runtime_tasks t JOIN runtime_permissions p ON p.task_id=t.id
            WHERE t.id=:task_id AND t.status=:status AND NOT t.session_archived AND t.session_deleted_at IS NULL
              AND (:status!='completed' OR t.notify_completion) AND p.state!='revoked'
              AND (p.expires_at IS NULL OR julianday(p.expires_at)>julianday('now'))
              AND NOT EXISTS (SELECT 1 FROM runtime_events e WHERE e.task_id=t.id AND e.id>:outcome
                AND e.type IN ('session_started','session_finished','user_message','material_scope_reset'))
              AND NOT EXISTS (SELECT 1 FROM runtime_input_queue WHERE task_id=t.id AND status='queued')
              AND NOT EXISTS (SELECT 1 FROM work_notice_state WHERE task=t.id AND outcome=:outcome AND read_at IS NOT NULL)
            ''', ref).fetchone()
        if not current:
            return None
        if attempt == 1 and not self.runtime.claim_desktop_outcome(task, ref['session_id'], ref['status'],
                input_id=ref['input_id'], expected=ref['outcome'], db=db):
            return None
        return (ref,)

    def _project(self, db, ref, status, attempt):
        if ref['status'] != 'completed':
            return
        key = f"desktop:{ref['task_id']}:{ref['outcome']}"
        if attempt > 1:
            key += f':{attempt}'
        if status == 'queued':
            snapshot = self.runtime.completion_snapshot(ref['task_id'], session_id=ref['session_id'],
                input_id=ref['input_id'], status='completed', db=db)
            if snapshot and snapshot['outcome'] == ref['outcome'] and snapshot['result']:
                self.runtime.record_delivery(ref['task_id'], snapshot['result']['id'], channel='desktop',
                    target='desktop', idempotency_key=key, status='sending', db=db)
            return
        delivery = db.execute("""SELECT id FROM runtime_delivery_attempts WHERE channel='desktop'
            AND idempotency_key=? AND status='sending'""", (key,)).fetchone()
        if delivery:
            state = {'shown': 'sent', 'failed': 'failed', 'unknown': 'unknown'}.get(status, 'not_delivered')
            self.runtime.finish_delivery(delivery['id'], state, db=db)


class CompanionNotices:
    """只发送已生成且仍属当前绑定的未读消息，不接触消息正文。"""

    def __init__(self, records, desktop, busy):
        self.records, self.desktop, self.busy = records, desktop, busy
        self.outbox = DesktopOutbox(records.store, 'companion', self._prepare, self._project)
        with records.store.session() as db:
            DesktopOutbox.install(db)
        records.enqueue_desktop = self.enqueue

    @staticmethod
    def enqueue(db, generation, message, owner, now):
        DesktopOutbox.enqueue(db, 'companion', dict(generation=generation, message=message, owner=owner),
                              now.timestamp() + 300)

    def dispatch(self):
        dispatch_desktop(self.outbox, self.desktop, self._send)

    def _send(self, owner, ack):
        return track_banner(self.desktop.proactive(owner), ack)

    def _prepare(self, db, ref, now, attempt):
        if self.busy() or self.records._quiet(db, self.records.clock()):
            return None
        eligible = db.execute('''SELECT 1 FROM proactive_chat_state s
            JOIN main_conversation_generations g ON g.proactive_session_id=s.proactive_session_id
            JOIN main_conversation_messages m ON m.session_id=g.proactive_session_id AND m.id=g.message_id
            JOIN main_conversation_sessions h ON h.id=m.session_id AND NOT h.archived
            WHERE s.id=1 AND s.enabled AND s.pause_reason!='manual' AND s.daily_limit>0
              AND g.id=:generation AND g.source='proactive' AND g.status='completed'
              AND m.id=:message AND m.session_id=:owner AND m.source='proactive'
              AND m.id>s.proactive_read_through AND NOT EXISTS (
                  SELECT 1 FROM main_conversation_messages x WHERE x.session_id=m.session_id AND x.id>m.id)
            ''', ref).fetchone()
        return (ref['owner'],) if eligible else None

    @staticmethod
    def _project(db, ref, status, attempt):
        result = {'shown': 'submitted', 'queued': 'unknown'}.get(status, status)
        db.execute('''UPDATE main_conversation_generations SET desktop_notice=:result
            WHERE id=:generation AND message_id=:message AND proactive_session_id=:owner
              AND source='proactive' AND status='completed' AND desktop_notice NOT IN ('withdrawn','submitted')''',
            dict(ref, result=result))
