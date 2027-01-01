"""固定 Skill 快照与办公容器之间的只读材料和交付边界。"""

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
import re
from zipfile import BadZipFile, ZipFile

from ..artifacts.delivery_validation import OFFICE_PACKAGES, content_issue
from ..artifacts.script_inputs import capture_script_inputs
from ..artifacts.script_outputs import capture_script_outputs
from ..policy.permissions import protected_project_path
from ..skills.package import read_package, SkillPackage
from .contracts import ToolCall
from .docker_sandbox import SandboxError

EXTENSIONS = {'.pdf', *OFFICE_PACKAGES, '.txt', '.md', '.csv', '.tsv', '.png', '.jpg', '.jpeg'}


def material_paths(policy, permission):
    return sorted(set(permission.read_files or ()) - set(map(str, policy.skill_read_paths)))


def input_name(index, source):
    return f'file-{index:03d}{Path(source).suffix.lower()}'


def readable(policy, permission, binding, path):
    args = {'path': str(path)}
    return (path.suffix.lower() in EXTENSIONS and not protected_project_path(path)
            and str(path) in (permission.read_files or ())
            and permission.review(ToolCall('office-input', 'read', args), binding).allowed
            and policy._read(args).allowed and path.resolve() == path)


@dataclass(frozen=True)
class OfficeInputs:
    package: SkillPackage
    snapshot: tuple

    @classmethod
    def capture(cls, policy, permission, binding):
        package = read_package(policy.skill_root)
        if package.digest != policy.skill_root.name:
            raise SandboxError('办公 Skill 快照与已安装版本不符')
        paths = [Path(item) for item in material_paths(policy, permission)]
        if any(not readable(policy, permission, binding, path) for path in paths):
            raise SandboxError('办公输入必须是逐项授权的普通文档')
        raw, manifest, failure = capture_script_inputs(paths)
        if failure:
            raise SandboxError(failure)
        return cls(package, (raw, [item | {'mount_source': 'snapshot'} for item in manifest], None))

    def authorized(self, policy, permission, binding):
        return (permission.skill_scripts and policy.skill_root.name == self.package.digest
                and all(readable(policy, permission, binding, Path(item['path'])) for item in self.snapshot[1]))

    def stage(self, directory):
        for item in self.package.files:
            target = directory / 'skill' / item.path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(item.content)
        with ZipFile(BytesIO(self.snapshot[0])) as archive:
            for index, item in enumerate(self.snapshot[1], 1):
                (directory / input_name(index, item['path'])).write_bytes(archive.read(item['entry']))


def freeze_delivery(source, target):
    """只交付稳定快照。后续命令修改 /outputs 时，不能改变已审查的文件。"""
    raw, manifest, failure = capture_script_outputs(source)
    if failure:
        raise SandboxError(failure)
    if raw is None:
        return []
    with ZipFile(BytesIO(raw)) as bundle:
        for item in manifest:
            name = item['path']
            if (not re.fullmatch(r'[\w ()-][\w .()-]{0,179}\.\w+', name)
                    or Path(name).suffix not in EXTENSIONS):
                raise SandboxError('交付区只允许单层办公文档或材料文件')
            data = bundle.read(name)
            if name.endswith('.pdf'):
                if not data.startswith(b'%PDF-') or b'%%EOF' not in data[-1024:]:
                    raise SandboxError('PDF 文件不完整')
            elif content_issue(name, data):
                raise SandboxError('办公文件内容或格式不正确')
            elif required := OFFICE_PACKAGES.get(Path(name).suffix):
                try:
                    with ZipFile(BytesIO(data)) as archive:
                        names = archive.namelist()
                        if (required not in names or '[Content_Types].xml' not in names
                                or len(set(names)) != len(names)
                                or any(n.startswith('/') or '..' in Path(n).parts or '\\' in n
                                       or n.lower().endswith('vbaproject.bin') for n in names)):
                            raise SandboxError('办公文件结构不受支持')
                except BadZipFile as exc:
                    raise SandboxError('办公文件损坏') from exc
            (target / name).write_bytes(data)
    return manifest
