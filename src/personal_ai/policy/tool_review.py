from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from difflib import unified_diff
from hashlib import sha256
import os
from pathlib import Path
import shlex
from stat import S_ISREG

from ..artifacts.delivery_validation import OFFICE_PACKAGES
from ..artifacts.file_evidence import FILE_EVIDENCE_LIMIT, capture_verified_file
from ..capabilities.registry import PiToolBinding
from ..capabilities.skill_shell import SkillShell, SkillShellError
from ..runtime.contracts import ToolCall
from ..runtime.docker_sandbox import DockerSandbox
from .permissions import ToolDecision


RUNTIME_SHELL_COMMANDS = frozenset({'pwd', 'printf'})
PROJECT_COMMAND_RESTRICTION = '项目任务不支持通用命令授权；固定脚本和项目检查需要单独核对范围。'


def _planned_diff(before, after, *, fromfile='before'):
    changes = unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                           n=0, fromfile=fromfile, tofile='after')
    return ''.join(line if line.endswith('\n') else line + '\n\\ No newline at end of file\n'
                   for line in changes)


@dataclass
class PolicyReview:
    """Synchronous, side-effect-free checks performed before a tool gateway runs."""

    allowed_roots: tuple[Path, ...] = ()
    writable_roots: tuple[Path, ...] = ()
    protected_roots: tuple[Path, ...] = ()
    read_only_roots: tuple[Path, ...] = ()
    task_delivery_root: Path | None = None
    allowed_commands: frozenset[str] = frozenset()
    docker_sandbox: DockerSandbox | None = None
    max_tool_calls: int | None = None
    skill_shell: SkillShell | None = None
    skill_root: Path | None = None
    office_kind: str | None = None
    additional_read_paths: tuple[Path, ...] = ()
    hook_context_root: Path | None = None
    hook_context_read: Callable[[Path], bool] | None = None
    skill_read_paths: tuple[Path, ...] = ()
    skill_invocation_path: Path | None = None
    model_skill_resource: Callable[[Path], Awaitable[bool]] | None = None
    skill_load_names: frozenset[str] = frozenset()
    skill_management_request_ids: frozenset[str] = frozenset()
    outside_workspace_read_exclusions: tuple[Path, ...] = ()
    private_roots: tuple[Path, ...] = ()
    project_delivery_root: Path | None = None
    project_runtime_state: Path | None = None
    project_checks: bool = False
    replay_read_digests: dict[Path, set[str]] | None = None
    replay_write_digests: dict[Path, str] = field(default_factory=dict)
    replay_output_bytes: dict[Path, bytes] = field(default_factory=dict)
    replay_edits: dict[Path, tuple[bytes, str, str]] = field(default_factory=dict)
    replay_write_results: dict[Path, bytes | None] = field(default_factory=dict)
    _tool_calls: int = field(default=0, init=False)

    def __post_init__(self):
        self.allowed_roots = tuple(Path(root).resolve() for root in self.allowed_roots)
        self.writable_roots = tuple(Path(root).resolve() for root in self.writable_roots)
        self.protected_roots = tuple(Path(root).resolve() for root in self.protected_roots)
        self.private_roots = tuple(Path(root).resolve() for root in self.private_roots)

    def review(self, call: ToolCall, binding: PiToolBinding, *, require_existing_read=False,
               approved_overwrite=None, verified_skill_resource=False, recheck=False) -> ToolDecision:
        arguments = call.arguments
        replay_digests = self.replay_read_digests
        if replay_digests is not None:
            native_path = arguments.get('path')
            path = Path(native_path) if isinstance(native_path, str) else None
            if binding.pi_name == 'write':
                if path in self.replay_write_results:
                    return ToolDecision(False, 'replay_write_already_dispatched')
                expected = self.replay_write_digests.get(path)
                if expected is None or approved_overwrite is not None:
                    return ToolDecision(False, 'outside_replay_write_scope')
                allowed = self._write_path(self._path(arguments))
                if not allowed.allowed:
                    return allowed
                if not isinstance(arguments.get('content'), str):
                    return ToolDecision(False, 'content_required')
                content = arguments['content'].encode('utf-8')
                if len(content) > FILE_EVIDENCE_LIMIT or sha256(content).hexdigest() != expected:
                    return ToolDecision(False, 'replay_write_evidence_changed')
                return self._reserve_call(ToolDecision(True, edit_preview={
                    'path': str(path), 'before_sha256': None, 'after_sha256': expected}))
            if binding.pi_name == 'edit':
                if path in self.replay_write_results:
                    return ToolDecision(False, 'replay_edit_already_dispatched')
                edit = self.replay_edits.get(path)
                if edit is None:
                    return ToolDecision(False, 'outside_replay_write_scope')
                raw, before, after = edit
                decision = self._edit(arguments, replay_before=raw)
                if not decision.allowed:
                    return decision
                if (decision.edit_preview['before_sha256'] != before
                        or decision.edit_preview['after_sha256'] != after):
                    return ToolDecision(False, 'replay_write_evidence_changed')
                return self._reserve_call(decision)
            if binding.pi_name != 'read':
                return ToolDecision(False, 'outside_replay_read_scope')
            digests = replay_digests.get(path)
            if not digests:
                return ToolDecision(False, 'outside_replay_read_scope')
            if path in self.replay_write_digests and self.replay_write_results.get(path) is None:
                return ToolDecision(False, 'replay_write_output_unavailable')
            if edit := self.replay_edits.get(path):
                _, before, after = edit
                if path in self.replay_write_results and self.replay_write_results[path] is None:
                    return ToolDecision(False, 'replay_edit_output_unavailable')
                digest = after if path in self.replay_write_results else before
                if digest not in digests:
                    return ToolDecision(False, 'outside_replay_read_phase')
                digests = {digest}
            if len(digests) != 1:
                return ToolDecision(False, 'replay_read_evidence_ambiguous')
        check = {
            'read': self._read,
            'bash': self._bash,
            'project_check': self._project_check,
            'edit': self._edit,
            'write': self._write,
        }.get(binding.pi_name)
        if binding.adapter == 'harness' and binding.capability == 'skill.manage':
            if set(arguments) != {'request_id'} or arguments['request_id'] not in self.skill_management_request_ids:
                return ToolDecision(False, 'skill_management_request_not_authorized')
            decision = ToolDecision(True)
        elif binding.capability == 'skill.load':
            if arguments['name'] not in self.skill_load_names:
                return ToolDecision(False, 'skill_not_in_frozen_catalog')
            decision = ToolDecision(True)
        elif binding.pi_name == 'read' and verified_skill_resource:
            decision = ToolDecision(True)
        elif check is None:
            if binding.risk_level not in {'read', 'analyze'}:
                return ToolDecision(False, 'unsupported_tool_risk')
            decision = ToolDecision(True)
        else:
            decision = check(arguments)
        if approved_overwrite is not None:
            preview = decision.edit_preview
            if (binding.pi_name != 'write' or decision.reason != 'overwrite_requires_explicit_authorization'
                    or preview is None or any(preview[key] != approved_overwrite[key] for key in (
                        'path', 'before_sha256', 'after_sha256'))):
                return ToolDecision(False, 'overwrite_target_changed', edit_preview=preview)
            decision = ToolDecision(True, edit_preview=preview, edit_snapshot=decision.edit_snapshot)
        if not decision.allowed:
            return decision
        if replay_digests is not None:
            data = self.replay_write_results.get(path, self.replay_output_bytes.get(path))
            if data is None:
                data, _ = capture_verified_file({'path': str(path), 'after_sha256': next(iter(digests))})
            if data is None or sha256(data).hexdigest() not in digests:
                return ToolDecision(False, 'replay_read_evidence_changed')
            decision = replace(decision, read_snapshot=data)
        # Native Pi reads can try alternate spellings when the exact target is missing.
        if (require_existing_read and Path(arguments['path']) not in self.replay_output_bytes
                and Path(arguments['path']) not in self.replay_write_results
                and not Path(arguments['path']).exists()):
            return ToolDecision(False, 'read_target_missing')
        return decision if recheck else self._reserve_call(decision)

    def _reserve_call(self, decision):
        if self.max_tool_calls is not None:
            if self._tool_calls >= self.max_tool_calls:
                return ToolDecision(False, 'tool_budget_exhausted')
            self._tool_calls += 1
        return decision

    def _path(self, arguments):
        path = arguments.get('path')
        if not isinstance(path, str) or not path.strip():
            return None
        return Path(path).expanduser().resolve()

    @staticmethod
    def _under(path, roots):
        return any(path == root or root in path.parents for root in roots)

    def visible_project_entry(self, path):
        try:
            return (path.resolve(strict=True) == path and not self._under(path, self.protected_roots)
                    and self._read({'path': str(path)}).allowed)
        except (OSError, RuntimeError, ValueError):
            return False

    def _read(self, arguments):
        path = self._path(arguments)
        if path is None:
            return ToolDecision(False, 'path_required')
        if self._other_task_delivery(path) or self._under(path, self.private_roots):
            return ToolDecision(False, 'protected_read_path')
        if self.hook_context_root is not None and path.is_relative_to(self.hook_context_root):
            if self.hook_context_read is not None and self.hook_context_read(path):
                return ToolDecision(True)
            return ToolDecision(False, 'path_outside_authorized_roots')
        if path in self.skill_read_paths:
            return ToolDecision(True)
        if not self._under(path, self.allowed_roots + self.additional_read_paths):
            return ToolDecision(False, 'path_outside_authorized_roots')
        if (not self._under(path, self.allowed_roots) and
                (path.name == '.env' or path.name.startswith('.env.')
                 or self._under(path, self.outside_workspace_read_exclusions))):
            return ToolDecision(False, 'protected_read_path')
        return ToolDecision(True)

    @property
    def project_command_unavailable(self):
        # 普通项目任务不开放通用命令；固定脚本和项目检查由各自的授权链审查。
        return (self.project_delivery_root is not None and not self.allowed_commands
                and not self.project_checks and self.skill_root is None)

    @property
    def office_skill(self):
        if self.skill_root is None:
            return False
        return bool(self.office_kind or (self.skill_root / 'outpost-office-v1' in self.skill_read_paths
                    and self.skill_root / 'scripts/outpost.py' in self.skill_read_paths))

    def _project_check(self, arguments):
        from .project_checks import ProjectCheck
        if not self.project_checks:
            return ToolDecision(False, 'project_checks_not_authorized')
        check = ProjectCheck.from_plan(arguments)
        if check is None:
            return ToolDecision(False, 'project_check_plan_invalid')
        timeout = arguments.get('timeout', 30)
        if self.docker_sandbox is None or not isinstance(timeout, int) or not 0 < timeout <= 120:
            return ToolDecision(False, 'project_check_requires_bounded_sandbox')
        return ToolDecision(True, project_check=check)

    def _bash(self, arguments):
        command = arguments.get('command')
        if not isinstance(command, str) or not command.strip():
            return ToolDecision(False, 'command_required')
        try:
            tokens = shlex.split(command)
        except ValueError:
            return ToolDecision(False, 'invalid_command_arguments')
        if self.project_checks:
            from .project_checks import ProjectCheck
            check = ProjectCheck.parse(arguments)
            if check:
                if self.docker_sandbox is None or not 0 < arguments.get('timeout', 30) <= 120:
                    return ToolDecision(False, 'project_check_requires_bounded_sandbox')
                return ToolDecision(True, project_check=check)
        if (self.docker_sandbox and arguments.get('timeout', 30) > 120
                and (self.office_skill or tokens and tokens[0] in self.allowed_commands)):
            return ToolDecision(False, 'sandbox_timeout_exceeds_120_seconds')
        if not tokens or tokens[0] not in self.allowed_commands:
            if self.office_skill:
                if self.docker_sandbox is None:
                    return ToolDecision(False, 'office_sandbox_unavailable')
                if (len(tokens) < 2 or tokens[0] not in ('python', 'python3', 'node')
                        or any('\x00' in token for token in tokens)):
                    return ToolDecision(False, 'office_requires_packaged_script')
                executable = '/usr/bin/node' if tokens[0] == 'node' else '/opt/venv/bin/python'
                # 遵循 Codex/Pi 的 Skill 约定：Skill 可以让模型生成一次性
                # 脚本。脚本只能在办公容器的 /work 或 /tmp 中运行，不能
                # 读取宿主路径；最终文件仍只能通过 /outputs 收集交付。
                if tokens[0] in ('python', 'python3') and tokens[1] == '-c':
                    if len(tokens) < 3 or len(tokens[2].encode()) > 128 * 1024:
                        return ToolDecision(False, 'office_script_invalid')
                    return ToolDecision(True, office_argv=(executable, '-c', *tokens[2:]))
                script = Path(tokens[1])
                if script.is_absolute() and (script.is_relative_to(Path('/work'))
                                             or script.is_relative_to(Path('/tmp'))):
                    if script.suffix != '.py' or '..' in script.parts:
                        return ToolDecision(False, 'office_requires_packaged_script')
                    return ToolDecision(True, office_argv=(executable, str(script), *tokens[2:]))
                if not script.is_absolute():
                    script = self.skill_root / script
                if (not script.is_relative_to(self.skill_root / 'scripts') or script not in self.skill_read_paths
                        or '..' in script.parts or script.suffix not in (
                            ('.js', '.mjs', '.cjs') if tokens[0] == 'node' else ('.py',))):
                    return ToolDecision(False, 'office_requires_packaged_script')
                relative = script.relative_to(self.skill_root)
                return ToolDecision(True, office_argv=(executable, f'/inputs/skill/{relative}', *tokens[2:]))
            if self.skill_shell is None:
                return ToolDecision(False, 'command_not_authorized')
            try:
                argv = self.skill_shell.command(command)
            except SkillShellError as error:
                return ToolDecision(False, f'skill_script_command_rejected: {error}')
            except (OSError, RuntimeError):
                return ToolDecision(False, 'skill_script_environment_unavailable: 无法准备固定运行时或隔离挂载，请检查宿主配置')
            return ToolDecision(True, shell_argv=argv)
        if any(char in command for char in ';|&><`$\r\n'):
            return ToolDecision(False, 'shell_operator_not_authorized')
        cwd = arguments.get('cwd')
        if cwd is not None:
            if not isinstance(cwd, str):
                return ToolDecision(False, 'invalid_working_directory')
            cwd_path = Path(cwd).expanduser().resolve()
            if not self._under(cwd_path, self.allowed_roots):
                return ToolDecision(False, 'working_directory_outside_authorized_roots')
        return ToolDecision(True)

    def _other_task_delivery(self, path):
        root = self.task_delivery_root
        return root is not None and path.is_relative_to(root.parent) and not path.is_relative_to(root)

    def _write_path(self, path):
        if path is None:
            return ToolDecision(False, 'path_required')
        if not self._under(path, self.writable_roots):
            return ToolDecision(False, 'write_path_outside_authorized_roots')
        if (self.project_runtime_state is not None and path.is_relative_to(self.project_runtime_state)
                and not path.is_relative_to(self.project_delivery_root)):
            return ToolDecision(False, 'protected_path')
        if self._other_task_delivery(path) or self._under(path, self.protected_roots + self.read_only_roots + self.private_roots):
            return ToolDecision(False, 'protected_path')
        if path.suffix.lower() in OFFICE_PACKAGES or path.suffix.lower() in {'.zip', '.gz', '.tgz', '.tar', '.bz2', '.xz', '.7z', '.rar'}:
            return ToolDecision(False, 'text_tool_cannot_create_archive')
        return ToolDecision(True)

    def _edit(self, arguments, *, replay_before=None):
        old, new = arguments.get('old_text'), arguments.get('new_text')
        if not isinstance(old, str) or not old or not isinstance(new, str):
            return ToolDecision(False, 'edit_requires_old_and_new_text')
        path = self._path(arguments)
        decision = self._write_path(path)
        if not decision.allowed:
            return decision
        limit = FILE_EVIDENCE_LIMIT
        try:
            if replay_before is None:
                if not path.is_file():
                    return ToolDecision(False, 'edit_target_not_a_file')
                with path.open('rb') as file:
                    raw = file.read(limit + 1)
            else:
                raw = replay_before
            content = raw.decode('utf-8-sig') if len(raw) <= limit else None
        except (OSError, UnicodeError):
            return ToolDecision(False, 'edit_target_unreadable')
        if content is None or len(new.encode('utf-8')) > limit:
            return ToolDecision(False, 'edit_preview_limit')
        if '\0' in content:
            return ToolDecision(False, 'edit_target_not_text')
        first_lf = content.find('\n')
        crlf = first_lf > 0 and content[first_lf - 1] == '\r'
        bom = '\ufeff' if raw.startswith(b'\xef\xbb\xbf') else ''
        content, old, new = (text.replace('\r\n', '\n').replace('\r', '\n') for text in (content, old, new))
        start = content.find(old)
        if start < 0 or content.find(old, start + 1) >= 0:
            return ToolDecision(False, 'edit_requires_unique_exact_match')
        if old == new:
            return ToolDecision(False, 'edit_has_no_changes')
        updated = content[:start] + new + content[start + len(old):]
        final_bytes = (bom + (updated.replace('\n', '\r\n') if crlf else updated)).encode('utf-8')
        if len(final_bytes) > limit:
            return ToolDecision(False, 'edit_preview_limit')
        return ToolDecision(True, edit_preview={'path': str(path), 'before_sha256': sha256(raw).hexdigest(),
                                                'after_sha256': sha256(final_bytes).hexdigest(),
                                                'diff': _planned_diff(content, updated)}, edit_snapshot=raw)

    def _write(self, arguments):
        content = arguments.get('content')
        if not isinstance(content, str):
            return ToolDecision(False, 'content_required')
        path = self._path(arguments)
        decision = self._write_path(path)
        if not decision.allowed:
            return decision
        proposed = content.encode('utf-8')
        limit = 256 * 1024
        if path.exists():
            reason = 'overwrite_requires_explicit_authorization'
            if len(proposed) > limit:
                return ToolDecision(False, reason)
            try:
                with open(path, 'rb', opener=lambda path, flags: os.open(
                        path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as file:
                    if not S_ISREG(os.fstat(file.fileno()).st_mode):
                        return ToolDecision(False, reason)
                    original = file.read(limit + 1)
                if len(original) > limit or b'\0' in original:
                    return ToolDecision(False, reason)
                before = original.decode('utf-8')
            except (OSError, UnicodeError):
                return ToolDecision(False, reason)
            return ToolDecision(False, reason, edit_preview={
                'path': str(path), 'before_sha256': sha256(original).hexdigest(),
                'after_sha256': sha256(proposed).hexdigest(), 'diff': _planned_diff(before, content),
            }, edit_snapshot=original)
        if len(proposed) > limit:
            return ToolDecision(False, 'write_preview_limit')
        return ToolDecision(True, edit_preview={'path': str(path), 'before_sha256': None,
                                                'after_sha256': sha256(proposed).hexdigest(),
                                                'diff': _planned_diff('', content, fromfile='/dev/null')})
