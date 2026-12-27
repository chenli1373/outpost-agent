"""任务待办从现有请求生成。真正做决定时必须重新核对请求编号。"""

from ..persistence.database import StateConflict
from ..persistence.repositories.deliveries import delivery_history, pending_deliveries
from ..persistence.repositories.project_watch import active_blocks
from .runtime_service import RuntimeService


def initial_authorization_hint(tool):
    # 拒绝记录只保留参数摘要，不从用户描述推测实际路径或命令。
    return {
        'read': '读取文件需要首次授权，请核对允许读取的文件',
        'write': '写入文件需要首次授权，请核对允许写入的目录',
        'edit': '编辑文件需要首次授权，请核对允许修改的目录',
        'bash': '执行命令需要首次授权，请核对执行范围',
        'web_fetch': '读取网页需要首次授权，请核对联网范围',
    }.get(tool, '工具等待首次授权')


class TaskDecisions:
    def __init__(self, service):
        self.service = service

    def pending(self):
        service = self.service
        result = []
        if isinstance(service, RuntimeService):
            for item in active_blocks(service.runtime.store):
                missing = {
                    'confirmation_or_configuration': '跟进受阻，请核对授权、项目规则和模型设置',
                    'material_unavailable': '跟进材料未核实，请核对文件、大小和读取权限',
                    'session_not_ready': '跟进受阻，请核对任务状态和剩余额度',
                }[item['reason']]
                result.append({**item, 'type': 'runtime_watch', 'missing': missing,
                               'action': f"打开 /tasks {item['task_id']}，用 /periodic 查看跟进计划"})
            for item in service.pending_local_requests():
                result.append({**item, 'type': 'runtime_local_approval', 'missing': '本次项目操作需要你核对'})
            for item in service.pending_web_requests():
                result.append({**item, 'type': 'runtime_web_approval', 'missing': '联网请求等待确认',
                               'action': f"打开 /tasks {item['task_id']} 核对本次联网请求"})
            for item in service.runtime.pending_initial_authorizations():
                number = item['task_id']
                result.append({**item, 'type': 'runtime_initial_authorization',
                               'missing': initial_authorization_hint(item['tool']),
                               'action': f'打开 runtime-chat {number}，用 /authorize 指定权限范围'})
        for item in service.background_confirmations():
            number = item['task_id']
            record = item['tool_record_id']
            result.append({**item, 'type': 'runtime_confirmation',
                           'missing': '工具执行结果需要人工确认',
                           'action': f'查看 runtime-show {number}，核实后用 runtime-resolve {number} '
                                     f'succeeded|failed|cancelled --tool-record-id {record} 记录结果',
                           'otherwise': '任务继续等待，不重放工具'})
        for item in service.background_write_approvals():
            number = item['task_id']
            record = item['tool_record_id']
            result.append({**item, 'type': 'runtime_write_approval',
                           'missing': '覆盖已有文件需要你批准',
                           'action': f'用 runtime-show {number} 查看 diff，确认后用 '
                                     f'runtime-approve-write {number} {record} 批准本次覆盖',
                           'otherwise': '保留现有文件'})
        for item in service.background_recoveries():
            number = item['task_id']
            result.append({**item, 'type': 'runtime_recovery',
                           'missing': '后台任务尚未被当前服务接管',
                           'action': f'用 runtime-show {number} 查看，决定继续后用 runtime-recover {number} 接管',
                           'otherwise': '不自动接管；接管后原暂停任务仍保持暂停'})
        if isinstance(service, RuntimeService):
            for item in pending_deliveries(service.runtime.store):
                number = item['task_id']
                conflict = item['state'] == 'conflict'
                result.append({**item, 'type': 'runtime_delivery',
                               'missing': '文件冲突待处理' if conflict else '成果保存失败',
                               'action': f'打开 /tasks {number}，' + (
                                   '用 /artifacts 核对差异' if conflict else '用 /artifacts retry 重新保存')})
        return result

    def history(self, *, before=None):
        return delivery_history(self.service.runtime.store, before=before)

    async def approve_write(self, task_id, tool_record_id):
        handle = await self.service.retry(task_id, overwrite_record_id=tool_record_id)
        if handle is None:
            raise StateConflict('没有匹配的覆盖提议或写权限已失效')
        return {'task_id': handle.task_id, 'session_id': handle.session_id,
                'status': self.service.status(handle.task_id)['status']}

    def reject_write(self, task_id, tool_record_id):
        if not self.service.runtime.reject_overwrite(task_id, tool_record_id):
            raise StateConflict('覆盖提议已变化或已处理')
        return self.service.status(task_id)

    async def decide_web(self, task_id, request_id, approved, *, once=False):
        if once:
            resolved = self.service.resolve_web_once(task_id, request_id, approved)
        else:
            resolved = await self.service.resolve_web_approval(task_id, request_id, approved)
        if not resolved:
            raise StateConflict('联网审批请求已失效，请查看当前任务。')
        return self.service.status(task_id)
