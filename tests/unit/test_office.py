from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from personal_ai.capabilities import ToolRegistry
from personal_ai.policy import PolicyReview, PermissionBroker
from personal_ai.runtime.docker_sandbox import DockerSandbox, SandboxError
from personal_ai.runtime.office import OfficeInputs, freeze_delivery, material_paths
from personal_ai.skills.package import read_package


@pytest.fixture
def office(tmp_path):
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'SKILL.md').write_text('# 表格任务')
    (source / 'outpost-office-v1').write_text('xlsx')
    (source / 'scripts').mkdir()
    (source / 'scripts/run.py').write_text('print(42)')
    package = read_package(source)
    root = source.rename(tmp_path / package.digest)
    sandbox = DockerSandbox('sha256:' + 'a' * 64, state=tmp_path, office_image='sha256:' + 'b' * 64)
    return PolicyReview(allowed_roots=(tmp_path,), skill_root=root,
                        skill_read_paths=tuple(root / file.path for file in package.files), docker_sandbox=sandbox)


def test_office_exec_only_accepts_frozen_package_scripts(office):
    for command in ['python -c print(42)', 'python /work/run.py', 'node scripts/run.py',
                    'python ../scripts/run.py', 'python scripts/run.pyx', 'bash run.sh']:
        assert not office._bash({'command': command}).allowed
    decision = office._bash({'command': "python scripts/run.py '文件 名'"})
    assert decision.allowed and decision.shell_argv is None
    assert decision.office_argv == ('/opt/venv/bin/python', '/inputs/skill/scripts/run.py', '文件 名')
    office.docker_sandbox = None
    assert not office._bash({'command': 'python scripts/run.py'}).allowed


def test_only_explicit_snapshot_survives_source_change(tmp_path, office):
    root = tmp_path / '材料'
    root.mkdir()
    source = root / '表格.xlsx'
    source.write_bytes(b'original')
    (root / 'unrelated.xlsx').write_bytes(b'private')
    permission = PermissionBroker()
    permission.authorize({'shell.command', 'document.read'}, skill_scripts=True,
                         read_files=[str(source), *map(str, office.skill_read_paths)],
                         expires_at=datetime.now(timezone.utc) + timedelta(minutes=1))
    binding = ToolRegistry().get('read')
    assert material_paths(office, permission) == [str(source)]
    inputs = OfficeInputs.capture(office, permission, binding)
    source.write_bytes(b'changed')
    staging = tmp_path / 'staging'
    inputs.stage(staging)
    assert (staging / 'file-001.xlsx').read_bytes() == b'original'
    assert sorted(file.name for file in staging.iterdir()) == ['file-001.xlsx', 'skill']
    (office.skill_root / 'scripts/run.py').write_text('changed')
    with pytest.raises(SandboxError, match='快照'):
        OfficeInputs.capture(office, permission, binding)
    permission.revoke()
    assert not inputs.authorized(office, permission, binding)


@pytest.mark.parametrize('name', ['bad.pdf', 'bad.xlsx', 'bad.docx', 'bad.sh', 'link.pdf'])
def test_invalid_delivery_is_rejected(tmp_path, name):
    output = tmp_path / 'output'
    output.mkdir()
    if name == 'link.pdf':
        (output / name).symlink_to(tmp_path / 'private')
    else:
        (output / name).write_bytes(b'bad file')
    with pytest.raises(SandboxError):
        freeze_delivery(output, tmp_path)
    assert not (tmp_path / name).exists()
