"""为已授权的 Skill 脚本构造隔离命令；不授予权限、不执行命令。"""

from dataclasses import dataclass
from pathlib import Path
import shlex

from ..artifacts.script_environment import FrozenScriptEnvironment


class SkillShellError(ValueError):
    pass


@dataclass(frozen=True)
class ScriptRuntime:
    """宿主配置的运行时，不接受模型提供的可执行文件或挂载目录。"""

    name: str
    executable: Path
    libraries: tuple[Path, ...] = ()


@dataclass(frozen=True)
class SkillShell:
    # 调用方创建该任务独占的临时工作目录；不能传入项目原目录或正式产物目录。
    workspace: Path
    skill_root: Path
    runtimes: tuple[ScriptRuntime, ...]
    read_files: tuple[Path, ...] = ()
    frozen_environment: FrozenScriptEnvironment | None = None

    def runtime_sources(self) -> dict[Path, Path]:
        """供准备阶段捕获现有全部运行时；目标路径与实际命令保持一致。"""
        paths = [Path('/lib')]
        if Path('/lib64').exists():
            paths.append(Path('/lib64'))
        for runtime in self.runtimes:
            paths.extend((runtime.executable.resolve(strict=True), *runtime.libraries))
        return {path: path.resolve(strict=True) for path in paths}

    def command(self, command: str, *, input_copies: dict[Path, Path] | None = None,
                frozen_environment: FrozenScriptEnvironment | None = None) -> tuple[str, ...]:
        """返回 exec argv，Shell 元字符不会被执行；外层沿用 Pi 超时和取消。"""
        try:
            words = shlex.split(command)
        except ValueError as error:
            raise SkillShellError('脚本命令引号不完整') from error
        # 先指出复合命令问题，避免把 cd 前缀误诊为未配置运行时。
        if any(word in {';', '|', '||', '&', '&&', '>', '>>', '<', '<<'} for word in words):
            raise SkillShellError('一次调用只执行一个 Skill 脚本，不支持 Shell 管道或重定向；'
                                  '删除 cd、&& 等前后缀，直接使用运行时名加包内脚本相对路径及参数')
        if not self.runtimes:
            raise SkillShellError('当前未配置脚本运行时')
        runtime = next((item for item in self.runtimes if words and words[0] == item.name), None)
        if runtime is None:
            names = '、'.join(item.name for item in self.runtimes)
            raise SkillShellError(f'命令首项必须是运行时名（{names}）；不是运行时缺失。'
                                  '不要在前面写 cd、ls、env 或运行时绝对路径；读取说明用 read，'
                                  '执行脚本直接写运行时名加包内脚本相对路径及参数')
        if len(words) < 2:
            raise SkillShellError('缺少包内脚本路径；运行时名之后填写已安装 Skill 内的脚本相对路径，再填写参数')
        if words[1].startswith('-'):
            raise SkillShellError('运行时名之后必须先写包内脚本路径，不能直接使用 -e、-c 或运行时选项；'
                                  '--help 等脚本选项应放在脚本路径之后')
        root = self.skill_root.resolve(strict=True)
        source = Path(words[1])
        if not source.is_absolute():
            source = root / source
        try:
            script = source.resolve(strict=True)
        except (OSError, RuntimeError) as error:
            raise SkillShellError('Skill 脚本不存在或无法解析') from error
        if not script.is_relative_to(root) or not script.is_file():
            raise SkillShellError('脚本必须属于本任务固定的已安装 Skill 包')
        argv = ['/usr/bin/bwrap', '--unshare-all', '--die-with-parent', '--cap-drop', 'ALL', '--clearenv',
                '--proc', '/proc', '--dev', '/dev', '--tmpfs', '/tmp']
        frozen_environment = frozen_environment or self.frozen_environment
        copies = frozen_environment.mounts() if frozen_environment is not None else None
        executable = runtime.executable if frozen_environment is not None else runtime.executable.resolve(strict=True)
        libraries = [Path('/lib')]
        if (copies is not None and Path('/lib64') in copies) or (copies is None and Path('/lib64').exists()):
            libraries.append(Path('/lib64'))
        for path in (*libraries, executable, *runtime.libraries):
            if copies is not None and path not in copies:
                raise SkillShellError('冻结运行环境缺少本次脚本所需挂载，不回退宿主环境')
            source = copies[path] if copies is not None else path
            argv.extend(('--ro-bind', str(source), str(path)))
        argv.extend(('--ro-bind', str(root), str(root)))
        if input_copies is not None and set(input_copies) != set(self.read_files):
            raise SkillShellError('冻结材料必须与本次获准材料集合完全一致')
        for path in self.read_files:
            # 文件授权不得扩大成整目录授权，也不跟随授权后替换的符号链接。
            source = input_copies[path] if input_copies is not None else path
            if not path.is_absolute() or '..' in path.parts:
                raise SkillShellError('材料挂载目标必须是规范的绝对路径')
            if not source.is_absolute() or source.resolve(strict=True) != source or not source.is_file():
                raise SkillShellError('脚本材料必须是当前获准的普通文件绝对路径')
            if path.is_relative_to(self.workspace) or source.is_relative_to(self.workspace):
                raise SkillShellError('只读材料不能位于脚本可写工作目录内')
            argv.extend(('--ro-bind', str(source), str(path)))
        argv.extend(('--bind', str(self.workspace), str(self.workspace), '--chdir', str(self.workspace), '--setenv', 'PATH', '/nonexistent',
                     '--', str(executable), str(script), *words[2:]))
        return tuple(argv)
