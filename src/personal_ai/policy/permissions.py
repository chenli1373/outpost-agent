from dataclasses import dataclass, field
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from ..capabilities.registry import PiToolBinding
from ..runtime.contracts import ToolCall
from ..domain.session import protected_project_path

if TYPE_CHECKING:
    from .project_checks import ProjectCheck, ProjectGrant

WEB_FETCH_ONCE = 'web_fetch_once'
WEB_SEARCH_ONCE = 'web_search_once'


@dataclass(frozen=True)
class ToolDecision:
    allowed: bool
    reason: str = ''
    edit_preview: dict | None = None
    edit_snapshot: bytes | None = None
    shell_argv: tuple[str, ...] | None = None
    read_snapshot: bytes | None = None
    directory: bool = False
    office_argv: tuple[str, ...] | None = None
    project_check: 'ProjectCheck | None' = None


@dataclass
class PermissionBroker:
    """Task-scoped capability grant checked before execution policy."""

    state: str = 'declared'
    capabilities: frozenset[str] = frozenset()
    expires_at: datetime | None = None
    read_files: frozenset[str] | None = None
    write_roots: frozenset[str] | None = None
    read_roots: frozenset[str] = frozenset()
    skill_scripts: bool = False

    project_root: Path | None = field(default=None, compare=False)
    project_identity: str | None = field(default=None, compare=False)
    project_access: Callable[[], bool] | None = field(default=None, compare=False)
    project_delivery: Path | None = field(default=None, compare=False)
    delivery_access: Callable[[], bool] | None = field(default=None, compare=False)
    unattended: bool = field(default=False, compare=False)
    project_read_only: bool = field(default=False, compare=False)
    project_grant: 'ProjectGrant | None' = field(default=None, compare=False)
    smart_check: Callable[[], bool] | None = field(default=None, compare=False)
    smart_command: Callable[[dict], bool] | None = field(default=None, compare=False)
    network_review: Callable[[ToolCall], ToolDecision] | None = field(default=None, compare=False)
    denied_operations: dict[tuple[str, str], None] = field(default_factory=dict, compare=False)

    @property
    def effective_state(self):
        if self.state == 'authorized' and self.smart_check and not self.smart_check():
            return 'expired'
        if self.state == 'authorized' and (
                self.expires_at is None or self.expires_at <= datetime.now(timezone.utc)):
            return 'expired'
        return self.state

    @classmethod
    def from_record(cls, record):
        expires_at = record['expires_at']
        read_files = record['read_files']
        write_roots = record['write_roots']
        return cls(record['state'], frozenset(record['capabilities']),
                   datetime.fromisoformat(expires_at) if expires_at else None,
                   frozenset(read_files) if read_files is not None else None,
                   frozenset(write_roots) if write_roots is not None else None,
                   frozenset(record.get('read_roots', ())), bool(record.get('skill_scripts', False)))

    def authorize(self, capabilities, *, expires_at: datetime, read_files=None, write_roots=None, renew=False, skill_scripts=None):
        if expires_at.utcoffset() is None or expires_at <= datetime.now(timezone.utc):
            raise ValueError('授权截止时间必须带时区，且晚于当前时间')
        capabilities = frozenset(capabilities)
        if skill_scripts is not None and type(skill_scripts) is not bool:
            raise ValueError('Skill 脚本授权必须是布尔值')
        if skill_scripts and 'shell.command' not in capabilities:
            raise ValueError('Skill 脚本执行需要同时授予 shell.command')
        if renew:
            if (self.state != 'authorized' or self.expires_at is None
                    or expires_at <= self.expires_at or capabilities != self.capabilities
                    or read_files is not None and frozenset(read_files) != self.read_files
                    or write_roots is not None and frozenset(write_roots) != self.write_roots
                    or skill_scripts is not None and skill_scripts != self.skill_scripts):
                return False
            if expires_at > datetime.now(timezone.utc) + timedelta(minutes=30):
                raise ValueError('授权续期最长为当前时间后 30 分钟')
            # 续期保留冻结范围，不重新解析可能已被替换的路径。
            read_files = write_roots = None
        elif self.effective_state in {'completed', 'expired'}:
            return False
        if read_files is not None:
            if not read_files or 'document.read' not in capabilities:
                raise ValueError('指定读取文件时必须同时授予 document.read')
            files = set()
            for value in read_files:
                path = Path(value)
                try:
                    if path.is_absolute() and (resolved := path.resolve(strict=True)).is_file():
                        files.add(str(resolved))
                        continue
                except (OSError, ValueError, RuntimeError):
                    pass
                raise ValueError('读取范围必须是存在的普通文件的绝对路径')
            self.read_files = frozenset(files)
        if write_roots is not None:
            if not write_roots or not ({'artifact.edit', 'artifact.write'} & capabilities):
                raise ValueError('指定写入范围时必须同时授予 artifact.edit 或 artifact.write')
            roots = set()
            for value in write_roots:
                path = Path(value)
                try:
                    if path.is_absolute() and (resolved := path.resolve(strict=True)).is_dir():
                        roots.add(str(resolved))
                        continue
                except (OSError, ValueError, RuntimeError):
                    pass
                raise ValueError('写入范围必须是存在的目录的绝对路径')
            self.write_roots = frozenset(roots)
        self.skill_scripts = ('shell.command' in capabilities and
                              (self.skill_scripts if skill_scripts is None else skill_scripts))
        self.capabilities = capabilities
        self.expires_at = expires_at.astimezone(timezone.utc)
        self.state = 'authorized'
        return True

    def revoke(self):
        if self.state == 'completed':
            return False
        self.state = 'revoked'
        return True

    def review(self, call: ToolCall, binding: PiToolBinding, *, replay_output=False, browse=False) -> ToolDecision:
        if binding.pi_name == 'project_check':
            from .project_checks import ProjectCheck
            if not ProjectCheck.from_plan(call.arguments):
                return ToolDecision(False, 'project_check_plan_invalid')
            if (not self.project_root or not self.project_grant or self.unattended or self.project_read_only
                    or self.effective_state not in {'declared', 'authorized'} or not self.project_access
                    or not self.project_access() or not self.project_grant.active()):
                return ToolDecision(False, 'project_check_grant_inactive')
            return ToolDecision(True)
        if (self.delivery_access and self.project_delivery and self.effective_state == 'declared'
                and not self.unattended and not self.project_read_only
                and binding.capability in {'document.read', 'artifact.write', 'artifact.edit'}):
            try:
                path = Path(call.arguments['path'])
                if (path.is_absolute() and path.is_relative_to(self.project_delivery) and path.resolve() == path
                        and not protected_project_path(path) and self.delivery_access()):
                    return ToolDecision(True)
            except (OSError, RuntimeError, TypeError, ValueError, KeyError):
                return ToolDecision(False, 'project_path_unresolvable')
        if self.project_root is not None:
            capability = binding.capability
            file_capability = capability in {'document.read', 'artifact.write', 'artifact.edit'}
            if self.unattended and not file_capability and capability != 'skill.load':
                return ToolDecision(False, 'unattended_tool_not_authorized')
            if capability == 'shell.command' and binding.pi_name == 'bash' and self.project_grant:
                from .project_checks import ProjectCheck
                if ProjectCheck.parse(call.arguments):
                    if (self.project_read_only or self.effective_state not in {'declared', 'authorized'}
                            or not self.project_access() or not self.project_grant.active()):
                        return ToolDecision(False, 'project_check_grant_inactive')
                    return ToolDecision(True)
            if file_capability:
                raw = Path(call.arguments['path'])
                try:
                    resolved = raw.resolve()
                except (OSError, RuntimeError, ValueError):
                    return ToolDecision(False, 'project_path_unresolvable')
                if any(protected_project_path(path) for path in (raw, resolved)):
                    return ToolDecision(False, 'protected_project_path')
                if not raw.is_absolute():
                    return ToolDecision(False, 'project_path_requires_absolute')
                if self.project_read_only and capability != 'document.read':
                    return ToolDecision(False, 'project_schedule_read_only')
                if not (resolved.is_relative_to(self.project_root) or
                        self.project_delivery is not None and resolved.is_relative_to(self.project_delivery)):
                    if capability != 'document.read' or str(resolved) not in (self.read_files or ()):
                        return ToolDecision(False, 'path_outside_trusted_project')
                else:
                    if self.state == 'revoked' or not self.project_access():
                        return ToolDecision(False, 'project_trust_revoked')
                    if capability != 'document.read' or replay_output or resolved.is_file():
                        return ToolDecision(True)
                    if not resolved.exists():
                        return ToolDecision(False, 'read_path_not_found')
                    if resolved.is_dir():
                        if (browse and not self.unattended and not self.project_read_only and raw == resolved
                                and self.project_identity and resolved.is_relative_to(self.project_root)
                                and self.effective_state in {'declared', 'authorized'}):
                            return ToolDecision(True, directory=True)
                        return ToolDecision(False, 'read_target_is_directory')
                    return ToolDecision(False, 'read_target_not_regular_file')
        state = self.effective_state
        if state == 'expired':
            return ToolDecision(False, 'permission_expired')
        if binding.capability == 'skill.load' and state in {'declared', 'authorized'}:
            return ToolDecision(True)
        if state != 'authorized':
            return ToolDecision(False, 'permission_not_authorized')
        if binding.capability == 'network.read' and self.network_review and not self.unattended:
            return self.network_review(call)
        if binding.capability not in self.capabilities:
            return ToolDecision(False, 'capability_not_authorized')
        if (binding.capability == 'shell.command' and self.smart_command is not None
                and not self.smart_command(call.arguments)):
            return ToolDecision(False, 'outside_smart_office_scope')
        if binding.capability == 'document.read' and (self.read_files is not None or self.read_roots):
            path = Path(call.arguments['path'])
            if not path.is_absolute():
                return ToolDecision(False, 'read_requires_absolute_path')
            try:
                resolved = path.resolve()
                if not (str(resolved) in (self.read_files or ())
                        or any(resolved.is_relative_to(root) for root in self.read_roots)):
                    return ToolDecision(False, 'path_outside_authorized_files')
                if replay_output:
                    return ToolDecision(True)
                # Only disclose file state after checking the resolved authorization scope.
                if not resolved.exists():
                    return ToolDecision(False, 'read_path_not_found')
                if resolved.is_dir():
                    return ToolDecision(False, 'read_target_is_directory')
                if not resolved.is_file():
                    return ToolDecision(False, 'read_target_not_regular_file')
                return ToolDecision(True)
            except (OSError, ValueError, RuntimeError):
                return ToolDecision(False, 'read_path_unresolvable')
        if binding.capability in {'artifact.edit', 'artifact.write'} and self.write_roots is not None:
            path = Path(call.arguments['path'])
            try:
                resolved = path.resolve()
                if path.is_absolute() and any(resolved == Path(root) or Path(root) in resolved.parents
                                              for root in self.write_roots):
                    return ToolDecision(True)
            except (OSError, ValueError, RuntimeError):
                pass
            return ToolDecision(False, 'path_outside_authorized_write_roots')
        return ToolDecision(True)
