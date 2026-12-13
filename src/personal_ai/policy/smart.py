"""仅为本次明确选择的已固定办公任务签发内存授权。"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import shlex

from ..runtime.office import EXTENSIONS, input_name
from ..skills.package import read_package
from .permissions import protected_project_path


def office_profile(sandbox, root=None):
    """由电脑端展示并确认。模型不能指定受信脚本目录或镜像。"""
    root = root or Path(__file__).resolve().parents[3] / 'office'
    image = sandbox.office_image if sandbox else None
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', image or ''):
        raise ValueError('需要先构建固定的办公镜像')
    entry = (root / 'outpost.py').read_bytes()
    packages = {}
    for name in ('pdf', 'docx', 'xlsx'):
        source = root / '.skills' / name
        if not source.exists():
            continue
        package = read_package(source)
        files = {item.path: item.content for item in package.files}
        if (files.get('outpost-office-v1') != name.encode() or files.get('scripts/outpost.py') != entry
                or package.document.metadata.get('name') != name):
            raise ValueError(f'{name} 入口与当前办公适配版本不一致，请先核对')
        packages[name] = package.digest
    if not packages:
        raise ValueError('请先准备办公 Skill')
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
        if (len(paths) > 32 or any(protected_project_path(p) or p.suffix.lower() not in EXTENSIONS for p in paths)
                or permission.read_roots != frozenset(map(str, paths))):
            raise ValueError('需要逐项确认普通办公文件')
        files = tuple((path, identity(path)) for path in paths)
        if sum(item[2] for _, item in files) > 32 * 1024 * 1024:
            raise ValueError('输入超过 32 MiB')
        deadline = permission.expires_at if files else datetime.now(timezone.utc) + timedelta(hours=6)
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
            if (len(words) != 3 or words[0] not in ('python', 'python3')
                    or words[1] != 'scripts/outpost.py'):
                return False
            spec = json.loads(words[2])
            if not isinstance(spec, dict) or not isinstance(spec.get('inputs', []), list):
                return False
            available = {f'/inputs/{input_name(i, path)}' for i, (path, _) in enumerate(self.files, 1)}
            return all(isinstance(item, str) and item in available for item in spec.get('inputs', []))
        except (ValueError, KeyError, TypeError, RecursionError):
            return False


def smart_profile(sandbox, root=None):
    """旧版仅办公的指纹不能授权执行项目测试。"""
    if not sandbox or not re.fullmatch(r'sha256:[0-9a-f]{64}', sandbox.image or ''):
        raise ValueError('需要固定的项目沙箱镜像')
    root = root or Path(__file__).resolve().parents[3] / 'office'
    profile = {'node_image': sandbox.image, 'image': None, 'packages': {}}
    if sandbox.office_image:
        if not re.fullmatch(r'sha256:[0-9a-f]{64}', sandbox.office_image):
            raise ValueError('需要固定的 Python 镜像')
        profile['image'] = sandbox.office_image
        if any((root / '.skills' / name).exists() for name in ('pdf', 'docx', 'xlsx')):
            profile['packages'] = office_profile(sandbox, root)['packages']
    return profile | {'fingerprint': sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()}
