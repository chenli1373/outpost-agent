"""Determine whether a Runtime turn may share resources."""
from ..resource_slots import ExecutionSlots

__all__ = ['ExecutionSlots', 'requires_exclusive_turn']


def requires_exclusive_turn(permission, *, private_delivery=None):
    # 按真实授权上界而非模型声称的操作划分。Pi 可在同一回合追加工具，
    # 无法证明全程只读时不做读锁升级，以免两个读者互等。
    if permission is None:
        return False
    # 只共享临时、逐文件授权且不能写宿主的隔离办公回合。普通脚本仍需独占。
    if (permission.skill_scripts and permission.smart_check and permission.smart_command
            and permission.project_read_only and not permission.project_grant
            and not permission.write_roots and not permission.delivery_access
            and permission.capabilities == {'document.read', 'shell.command'}):
        return False
    # 仅能在本任务专属目录新建文件的回合不会修改共享原件。覆盖审批仍由调用方独占。
    if (private_delivery is not None and permission.project_root is None and not permission.project_grant
            and not permission.skill_scripts and permission.capabilities == {'artifact.write'}
            and permission.write_roots == {str(private_delivery)} and permission.effective_state == 'authorized'):
        try:
            return private_delivery.resolve(strict=True) != private_delivery or not private_delivery.is_dir()
        except (OSError, RuntimeError):
            return True
    return bool((permission.project_root is not None and not permission.project_read_only)
                or permission.project_grant or permission.skill_scripts
                or permission.capabilities - {'document.read', 'network.read', 'skill.load'})
