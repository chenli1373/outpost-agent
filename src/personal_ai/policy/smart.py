"""仅为本次明确选择的已固定办公任务签发内存授权。"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import shlex

from ..runtime.office import EXTENSIONS, input_name
from .permissions import protected_project_path


def office_profile(sandbox, skill_library=None):
    """由电脑端展示并确认当前已安装的办公 Skill 与固定镜像。"""
    image = sandbox.office_image if sandbox else None
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', image or ''):
        raise ValueError('需要先构建固定的办公镜像')
    if skill_library is None:
        raise ValueError('需要通过 Skill Library 读取已安装办公 Skill')
    packages = {name: item['digest'] for name, item in skill_library.office_packages().items()}
    if not packages:
        raise ValueError('请先在 Outpost Skill 目录安装带办公入口的 Skill')
    profile = {'image': image, 'packages': packages}
    return profile | {'fingerprint': sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()}


def identity(path):
    stat = path.stat()
    if not path.is_file() or path.resolve(strict=True) != path:
        raise ValueError('办公授权仅限普通文件')
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@dataclass(frozen=True)
class OfficeGrant:
    session_id: int
    revision: str
    digest: str
    image: str
    expires_at: datetime
    files: tuple

    @classmethod
    def issue(cls, profile, session_id, digest, sandbox, paths, permission):
        if not sandbox or sandbox.office_image != profile['image'] or digest not in profile['packages'].values():
            raise ValueError('办公包或镜像与已确认的版本不一致')
        paths = sorted(set(paths))
        authorized_files = permission.read_files or frozenset()
        authorized_roots = permission.read_roots or frozenset()
        requested = frozenset(map(str, paths))
        if (len(paths) > 32 or any(protected_project_path(p) or p.suffix.lower() not in EXTENSIONS for p in paths)
                or not requested <= (authorized_files | authorized_roots)
                or not authorized_roots <= requested):
            raise ValueError('需要逐项确认普通办公文件')
        files = tuple((path, identity(path)) for path in paths)
        if sum(item[2] for _, item in files) > 32 * 1024 * 1024:
            raise ValueError('输入超过 32 MiB')
        deadline = permission.expires_at or datetime.now(timezone.utc) + timedelta(minutes=30)
        return cls(session_id, profile['revision'], digest, profile['image'], deadline, files)

    def valid(self, revision):
        if self.revision != revision or datetime.now(timezone.utc) >= self.expires_at:
            return False
        try:
            return all(identity(path) == expected for path, expected in self.files)
        except (OSError, ValueError, RuntimeError):
            return False

    def allows(self, arguments):
        # Pi 补入宿主 cwd；办公执行器始终使用容器里的 /work。
        try:
            words = shlex.split(arguments['command'])
            if len(words) < 2 or words[0] not in ('python', 'python3'):
                return False
            if words[1] == '-c':
                return len(words) >= 3 and len(words[2].encode()) <= 128 * 1024
            script = Path(words[1])
            if script.is_absolute():
                return ((script.is_relative_to(Path('/work')) or script.is_relative_to(Path('/tmp')))
                        and script.suffix == '.py' and '..' not in script.parts)
            if (script.parts[:1] != ('scripts',) or '..' in script.parts
                    or script.suffix != '.py'):
                return False
            if script.as_posix() == 'scripts/outpost.py':
                if len(words) != 3:
                    return False
                spec = json.loads(words[2])
                if not isinstance(spec, dict) or not isinstance(spec.get('inputs', []), list):
                    return False
                available = {f'/inputs/{input_name(i, path)}' for i, (path, _) in enumerate(self.files, 1)}
                return all(isinstance(item, str) and item in available for item in spec.get('inputs', []))
            # 外部办公 Skill 的脚本参数仍只在固定办公容器中解析；不允许
            # shell 运算符、绝对路径或跳出 scripts/ 的路径。
            return True
        except (ValueError, KeyError, TypeError, RecursionError):
            return False


def smart_profile(sandbox, skill_library=None):
    """生成项目检查与办公 Skill 的统一信任指纹。"""
    if not sandbox or not re.fullmatch(r'sha256:[0-9a-f]{64}', sandbox.image or ''):
        raise ValueError('需要固定的项目沙箱镜像')
    profile = {'node_image': sandbox.image, 'image': None, 'packages': {}}
    if sandbox.office_image:
        if not re.fullmatch(r'sha256:[0-9a-f]{64}', sandbox.office_image):
            raise ValueError('需要固定的 Python 镜像')
        profile['image'] = sandbox.office_image
        if skill_library is not None:
            try:
                profile['packages'] = office_profile(sandbox, skill_library)['packages']
            except ValueError:
                pass
    return profile | {'fingerprint': sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()}


def desktop_profile(sandbox, mode, skill_library=None):
    """Bind confirmation to one approval strategy and available offline check images."""
    if mode not in {'auto', 'full'}:
        raise ValueError('未知工作权限')
    profile = {'desktop_mode': mode, 'node_image': None, 'image': None, 'packages': {}}
    if sandbox:
        checks = smart_profile(sandbox, skill_library)
        profile.update(node_image=checks['node_image'], image=checks['image'], packages=checks['packages'])
    return profile | {'fingerprint': sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()}
