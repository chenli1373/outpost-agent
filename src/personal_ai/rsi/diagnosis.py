"""从本轮实际操作区分权限受限、材料缺失和执行故障。"""

_READ_PERMISSION = {'path_outside_authorized_files', 'path_outside_authorized_roots', 'capability_not_authorized'}
_BAD_TARGET = {'read_path_not_found', 'read_target_is_directory', 'read_target_not_regular_file'}
_WRITE_PERMISSION = {'path_outside_authorized_write_roots', 'capability_not_authorized'}


def delivery_issue(calls):
    """只说明本轮有证据的限制。后续成功操作不能证明先前失败的目标也完成了。"""
    reads = [item for item in calls if item['tool'] in ('read', 'document.read')]
    writes = [item for item in calls if item['tool'] in ('write', 'edit', 'artifact.write', 'artifact.edit')]
    if any(item['status'] == 'ok' for item in writes):
        return None
    if writes and writes[-1]['status'] == 'denied' and writes[-1]['reason'] in _WRITE_PERMISSION:
        return {'category': 'permission_required', 'operation': 'write',
                'message': '文件未能保存到指定位置。可以换到已允许的文件夹，或先查看草稿。'}
    if writes or not reads or any(item['status'] == 'ok' for item in reads):
        return None
    last = reads[-1]
    if last['status'] != 'denied':
        return None
    if last['reason'] in _READ_PERMISSION:
        return {'category': 'permission_required', 'operation': 'read',
                'message': '这次读取文件时没有获得权限。可以直接附上材料，或在文件所在的目录重新发起任务。'}
    if last['reason'] in _BAD_TARGET:
        return {'category': 'input_required', 'operation': 'read',
                'message': '没找到可读取的文件。请检查文件名和位置，也可以直接附上材料。'}
    return None


def decision(origin, category, layer=None, *, exhausted=False, unchanged=False):
    """只引用原任务/修订编号。各执行器仍负责冻结证据、预算和审批。"""
    if exhausted or unchanged:
        route = 'keep_original'
    elif category in ('external_condition', 'waiting_user', 'input_required', 'permission_required',
                      'state_conflict', 'awaiting_recovery', 'paused', 'manual_review'):
        route = 'wait'
    elif layer in ('harness', 'skill'):
        route = layer
    elif category == 'investigate':
        route = 'check_evidence'
    elif category == 'preference':
        route = 'memory'
    elif category in ('in_progress', 'execution_failure', 'candidate_failure', 'protocol_failure'):
        route = 'continue'
    else:
        route = 'observe'
    return dict(origin=origin, route=route, category=category)


def feedback_kind(text, *, choice=False):
    """短评只做分流，不从用户描述推定程序故障或授权修改。"""
    import re
    from ..domain.preference import one_off_feedback, practice_key
    text = text.strip().rstrip('。！!')
    if one_off_feedback(text) or (not re.search(r'以后|今后|长期|下次也', text) and
                                  re.search(r'本稿|仅此|这一次|临时|这次|这回|这份|先不记', text)):
        return 'temporary'
    if re.search(r'反复|总是|每次都|又一次', text) and re.search(r'漏|错误|丢失|失败|重复|没按|忘了', text):
        return 'investigate'
    if re.search(r'授权|权限|删除|覆盖|支付|转账|自动发送|外发|执行命令|[?？\n]', text):
        return 'task'
    if re.fullmatch(r'(?:很好|挺好|不错|满意|可以了|没问题|谢谢|好评)', text):
        return 'accepted_feedback'
    if choice or practice_key(text)[0] or re.match(r'^(?:请)?(?:以后|今后|往后|记住|默认|我喜欢|我偏好|我习惯)', text):
        return 'preference'
    return 'task'


def require_revision(feedback):
    from ..persistence.database import StateConflict
    kind = feedback_kind(feedback)
    if not feedback.strip():
        raise StateConflict('个人 Skill 修订需要明确反馈')
    if kind == 'temporary':
        raise StateConflict('这条反馈含有临时限制，未提交技能建议。想长期保留的做法可以单独告诉我。')
    if kind == 'accepted_feedback':
        raise StateConflict('没有需要修改的具体问题，已保留原版。')


class RevisionLoop:
    """Shared per-run retry policy. Persistent attempt and cost limits remain authoritative."""
    def __init__(self, origin, category):
        self.origin, self.category = origin, category
        self.failed = set()

    def after_failure(self, proposal, reason, *, exhausted=False):
        from hashlib import sha256
        fingerprint = (sha256(proposal.strip().encode()).digest(), reason)
        repeated = fingerprint in self.failed
        self.failed.add(fingerprint)
        return decision(self.origin, self.category, unchanged=repeated, exhausted=exhausted)
