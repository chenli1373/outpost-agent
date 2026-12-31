"""Ubuntu desktop notifications for committed Runtime outcomes."""

import asyncio
from contextlib import suppress
import logging
import os
from pathlib import Path
import sys


logger = logging.getLogger(__name__)
_TITLES = {
    'project_watch_blocked': '项目跟进受阻，请查看待办',
    'project_watch_changed': '项目任务状态有变化，请查看简报',
    'completed': '任务已完成',
    'failed': '任务失败',
    'blocked': '任务需要处理',
    'awaiting_user': '任务等待确认',
    'write_approval': '任务等待覆盖审批',
    'initial_authorization': '任务等待工具授权',
    'output_limit': '任务达到输出上限',
    'context_limit': '任务达到上下文上限',
    'iteration_limit': '任务达到运行上限',
}


class DesktopNotifications:
    def __init__(self, state, port, *, enabled=True):
        self.state = state
        self.port = port
        self.enabled = enabled
        self.jobs = set()
        self.proactive_jobs = set()

    @property
    def available(self):
        return self.enabled and bool(os.environ.get('DBUS_SESSION_BUS_ADDRESS') or (
            os.environ.get('XDG_SESSION_TYPE') == 'x11' and os.environ.get('DISPLAY')))

    def finished(self, event):
        status = event['status']
        if not self.available or status not in _TITLES:
            return
        command = 'runtime-chat' if status in {'awaiting_user', 'write_approval', 'initial_authorization'} else 'runtime-show'
        return self._queue(self._send(event['task_id'], _TITLES[status], command, outcome=event.get('outcome')))

    def scheduled(self, plan_id, title, on_result):
        if not self.available:
            return False
        job = self._queue(self._send(plan_id, title, 'schedule-notice'))

        def completed(task):
            if task.cancelled() or task.exception() is not None:
                on_result('unknown')
            else:
                on_result('suppressed' if task.result() is None else 'shown' if task.result() else 'failed')

        job.add_done_callback(completed)
        return True

    def proactive(self, task_id):
        if self.available:
            job = self._queue(self._send(task_id, '主动聊天有一条未读消息', 'proactive-chat-open'))
            self.proactive_jobs.add(job)
            return job

    def withdraw_proactive(self):
        for job in tuple(self.proactive_jobs):
            if not job.cancelling():
                job.cancel()

    def discovered(self, number):
        if self.available:
            self._queue(self._send(number, '发现一项待处理建议', 'discovery-show'))

    def work_observation(self, suggestion):
        if not self.available or not suggestion.get('task_ids'):
            return
        title = f"{suggestion.get('label', '工作观察')}：{suggestion.get('titles', [''])[0]}"[:120]
        return self._queue(self._send(suggestion['task_ids'][0], title, 'runtime-show'))

    def _queue(self, send):
        job = asyncio.create_task(send)
        self.jobs.add(job)
        job.add_done_callback(self._remember_job)
        return job

    def _remember_job(self, job):
        self.jobs.discard(job)
        self.proactive_jobs.discard(job)
        if not job.cancelled() and (error := job.exception()) is not None:
            logger.warning('桌面通知后台任务失败 (%s)', type(error).__name__)

    async def _send(self, number, title, command, *, outcome=None):
        process = None
        startup = asyncio.create_task(asyncio.create_subprocess_exec(
            '/usr/bin/python3', str(Path(__file__).with_name('desktop_worker.py')), title, str(number),
            sys.executable, str(self.state), str(self.port), command, str(outcome or 0),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        ))
        try:
            try:
                process = await asyncio.shield(startup)
            except asyncio.CancelledError:
                # 先取得已在启动的进程句柄，再由 finally 终止并回收。
                process = await startup
                raise
            code = await asyncio.wait_for(process.wait(), timeout=135)
            if code == 3:
                return None  # 前台或系统免打扰，不能记为已送达。
            if code:
                logger.warning('%s #%s 的桌面通知发送失败', command, number)
                return False
            return True
        except OSError as error:
            logger.warning('桌面通知进程失败 (%s)', type(error).__name__)
            if process is not None:
                raise
            return False
        finally:
            if process is not None and process.returncode is None:
                with suppress(ProcessLookupError):
                    process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=4)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()

    async def close(self):
        jobs = tuple(self.jobs)
        for job in jobs:
            if not job.cancelling():
                job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
