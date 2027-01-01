"""只在调用方已确认可见性后，从一次执行的事件还原面向用户的说明。"""
from dataclasses import dataclass
import json
from pathlib import PurePosixPath
import re

from ...domain.calls import TRANSIENT_PROVIDER_ERRORS
from ...domain.delivery import DeliveryCheck


_NAME = re.compile(r'[\w -]{1,60}(?:\.[\w-]{1,16}){1,3}')


def target_reference(db, task, session, model, tool, path):
    # 工具参数不进入事件。只引用用户原文明确给出的文件名，不从系统指令提取。
    if tool not in {'read', 'edit', 'write'} or not model or not isinstance(path, str):
        return {}
    name = PurePosixPath(path).name
    if not _NAME.fullmatch(name):
        return {}
    row = db.execute('''SELECT u.id,u.input_text FROM runtime_model_calls m
        JOIN runtime_events e ON e.id=m.input_event_id AND e.session_id=m.session_id AND e.type='user_message'
        JOIN runtime_messages u ON u.id=json_extract(e.detail,'$.input_id') AND u.session_id=e.session_id
        WHERE m.id=? AND m.task_id=? AND m.session_id=? AND u.role='user' ''', (model, task, session)).fetchone()
    if row and (match := re.search(r'(?<![\w.\-])'+re.escape(name)+r'(?![\w.\-])', row[1] or '')):
        return {'target_span': [row[0], *match.span()]}
    return {}


@dataclass(frozen=True)
class WorkOutcome:
    reason: str
    check: DeliveryCheck
    tool: str = ''
    denied: bool = False
    target: str = ''
    writes: int = 0

    def explanation(self):
        subject = f'「{self.target}」' if self.target else '文件'
        if self.reason == 'read_path_not_found' and self.tool == 'read' and self.target:
            return f'在指定位置没找到{subject}，没能读取内容。可以直接把文件拖进对话，或告诉我它现在的位置。'
        if self.reason == 'read_target_is_directory' and self.tool == 'read':
            return '指定的位置是文件夹，没能读取文件内容。请告诉我具体文件名，或直接把文件拖进对话。'
        if self.reason == 'file_delivery_missing' and self.check.missing:
            verified = len(self.check.matched)
            prefix = f'已有 {verified} 份文件通过检查。' if verified else ''
            missing = self.missing_summary()
            action = {'write': '写入', 'edit': '修改'}.get(self.tool)
            if self.denied and action:
                cause = f'{action}{subject}没有通过审批，这一步没有执行。'
                if not self.check.matched and self.check.missing == ('*',):
                    return cause
                return prefix + cause + missing
            return prefix + missing
        return None

    def missing_summary(self):
        labels = {'snapshot_mismatch': '内容与保存时不一致', 'invalid_format': '格式不符合要求',
                  'empty': '文件是空的', 'empty_or_binary': '没有可读的文本'}
        invalid = dict(self.check.invalid)
        missing = self.check.missing
        if len(missing) == 1 and missing[0] == '*' and not invalid:
            return '还有一份输出文件未通过交付核验。' if self.check.matched else '这次没有生成可交付的文件。'
        names = []
        for slot in missing[:3]:
            if extension := re.fullmatch(r'\*\.([A-Za-z0-9]{1,16})', slot):
                name = f'{extension[1].upper()} 文件'
            else:
                name = f'「{slot}」' if _NAME.fullmatch(slot) else '一份文件'
            if issue := labels.get(invalid.get(slot)):
                name += f'（{issue}）'
            names.append(name)
        suffix = f'等 {len(missing)} 份文件' if len(missing) > 3 else ''
        return '这次未能交付的输出：' + '、'.join(names) + suffix + '。'


def failure_detail(db, task, status, reason, *, outcome=None, fallback=None):
    if reason not in TRANSIENT_PROVIDER_ERRORS and reason not in {
        'file_delivery_missing', 'read_path_not_found', 'read_target_is_directory',
        'model_budget', 'model_timeout', 'tool_result_missing', 'output_limit', 'max_turns',
        'tool_recovery_exhausted', 'context_limit', 'tool_budget_exhausted',
    }:
        return None
    # 不能按要求版本找最近一次失败：同一版可重跑，通知也可能晚于重跑到达。
    end = db.execute('''SELECT id,session_id,detail,type FROM runtime_events WHERE task_id=?
        AND type IN ('session_finished','user_message','material_scope_reset','session_started')
        AND id<=? ORDER BY id DESC LIMIT 1''', (task, outcome if outcome is not None else 2**63-1)).fetchone()
    if not end or end[3] != 'session_finished':
        return None
    event, session, data, _ = end
    if outcome is not None and (event != outcome or db.execute('''SELECT 1 FROM runtime_events
            WHERE task_id=? AND type='material_scope_reset' AND id>? LIMIT 1''', (task, event)).fetchone()):
        return None
    final = json.loads(data)
    if (final.get('status'), final.get('reason')) != (status, reason):
        return None
    start = db.execute('''SELECT max(id) FROM runtime_events WHERE task_id=? AND id<?
        AND type IN ('session_finished','user_message','material_scope_reset','session_started')''',
        (task, event)).fetchone()[0]
    if not start:
        return None
    records = db.execute('''SELECT type,detail FROM runtime_events WHERE task_id=? AND session_id=?
        AND id>? AND id<? AND type IN ('tool_proposed','delivery_checked','artifact_written',
            'model_provider_retry','model_provider_deferred') ORDER BY id DESC''',
        (task, session, start, event))
    writes = 0
    retry = None
    check = call = None
    for kind, detail in records:
        if kind.startswith('model_provider_') and retry is None:
            retry = (kind, json.loads(detail))
        elif kind == 'delivery_checked' and check is None:
            check = json.loads(detail)
        elif kind == 'tool_proposed' and call is None:
            call = json.loads(detail)
        elif kind == 'artifact_written' and json.loads(detail).get('kind') == 'runtime_file':
            writes += 1
    check = check or {}
    delivery = DeliveryCheck(*(tuple(check.get(key, ())) for key in ('matched', 'missing', 'invalid')))
    tool = target = ''
    denied = False
    if call:
        row = db.execute('''SELECT tool,status,reason FROM runtime_tool_calls
            WHERE id=? AND task_id=? AND session_id=?''', (call.get('record'), task, session)).fetchone()
        denied = bool(row and tuple(row)[1:] == ('denied', 'local_approval_denied'))
        if row and reason == 'tool_recovery_exhausted' and row[1] in {'failed', 'denied', 'invalid'}:
            if row[0] == 'skill' and row[2] == 'skill_load_failed':
                fallback = '重试后仍未能加载所需的 Skill。请检查原版本是否还在，以及配套文件是否完整。'
            else:
                step = {'read': '读取材料', 'write': '写入文件', 'edit': '修改文件', 'bash': '执行命令',
                        'web_search': '搜索资料', 'web_fetch': '打开网页'}.get(row[0])
                if step:
                    fallback = f'多次尝试{step}仍未成功，已停止重复操作。可在任务详情查看操作记录。'
        if row and (reason == row[2] or (denied and reason == 'file_delivery_missing')):
            tool = row[0]
            span = call.get('target_span')
            if isinstance(span, list) and len(span) == 3 and all(type(x) is int and x >= 0 for x in span):
                source = db.execute("SELECT input_text FROM runtime_messages WHERE id=? AND session_id=? AND role='user'",
                                    (span[0], session)).fetchone()
                if source and _NAME.fullmatch(name := (source[0] or '')[span[1]:span[2]]):
                    target = name
    result = WorkOutcome(reason, delivery, tool, denied, target, writes)
    explanation = result.explanation() or fallback
    if reason in TRANSIENT_PROVIDER_ERRORS and explanation:
        explanation = explanation.rstrip('。') + '。'
        if retry and not db.execute('''SELECT 1 FROM runtime_model_calls WHERE task_id=? AND session_id=?
                AND id=? AND status='failed' AND stop_reason=?''',
                (task, session, retry[1].get('model_call_id'), reason)).fetchone():
            retry = None
        if retry and retry[0] == 'model_provider_deferred' and retry[1].get('reason') == reason:
            explanation += '已暂缓请求，避免重复调用。'
        elif retry and retry[0] == 'model_provider_retry':
            explanation += '自动重试后仍未完成。'
        explanation += '请先核对已有结果，再决定是否重试。' if writes else '请稍后在原任务中重试。'
    if explanation and result.writes and not result.check.matched:
        return explanation + f'这次有 {result.writes} 次文件写入记录，但还不能确认最终文件符合要求。'
    return explanation
