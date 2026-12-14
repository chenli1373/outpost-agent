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
