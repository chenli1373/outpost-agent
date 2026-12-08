"""小型真实文件快照验证，不创建整份宿主库副本。"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
import shutil

import pytest

from personal_ai.artifacts.script_environment import ScriptEnvironmentCache, ScriptEnvironmentError
from personal_ai.capabilities.skill_shell import SkillShell, ScriptRuntime, SkillShellError


@pytest.fixture
def environment(tmp_path):
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'library.so').write_bytes(b'original\0library')
    (source / 'empty').mkdir()
    (source / 'library-link.so').symlink_to('library.so')
    (source / 'outside-link.so').symlink_to('/not-mounted/private')
    (source / 'library.so').chmod(0o755)
    cache = ScriptEnvironmentCache(tmp_path / 'cache')
    return source, cache


def test_snapshot_keeps_original_bytes_modes_and_links_after_source_deleted(environment):
    source, cache = environment
    frozen = cache.capture({Path('/lib'): source})
    mounted = frozen.mounts()[Path('/lib')]
    assert (mounted / 'library.so').stat().st_ino != (source / 'library.so').stat().st_ino
    (source / 'library.so').write_bytes(b'changed')
    shutil.rmtree(source)
    reopened = ScriptEnvironmentCache(cache.root).load(frozen.digest)
    assert reopened == frozen
    assert (mounted / 'library.so').read_bytes() == b'original\0library'
    assert (mounted / 'library.so').stat().st_mode & 0o777 == 0o755
    assert (mounted / 'empty').is_dir()
    assert os.readlink(mounted / 'outside-link.so') == '/not-mounted/private'
    assert os.readlink(mounted / 'library-link.so') == 'library.so'


def test_equal_contents_share_object_and_source_change_creates_new_object(environment):
    source, cache = environment
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(lambda _: cache.capture({Path('/lib'): source}), range(2))
    assert first == second
    old = first.mounts()[Path('/lib')] / 'library.so'
    (source / 'library.so').write_bytes(b'new version')
    updated = cache.capture({Path('/lib'): source})
    assert updated.digest != first.digest
    assert old.read_bytes() == b'original\0library'
    assert len([p for p in cache.root.iterdir() if p.is_dir()]) == 2


@pytest.mark.parametrize('kind', ['bytes', 'mode', 'mtime', 'link', 'missing', 'manifest', 'directory-link'])
def test_tampered_snapshot_is_rejected_without_replacing_old_evidence(environment, kind):
    source, cache = environment
    frozen = cache.capture({Path('/lib'): source})
    target = frozen.mounts()[Path('/lib')] / 'library.so'
    if kind == 'bytes':
        target.write_bytes(b'changed bytes')
    elif kind == 'mode':
        target.chmod(0o644)
    elif kind == 'mtime':
        info = target.stat()
        os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
    elif kind == 'link':
        target.unlink(); target.symlink_to(source / 'library.so')
    elif kind == 'missing':
        target.unlink()
    elif kind == 'manifest':
        (frozen.root / 'manifest.json').write_text('{}')
    elif kind == 'directory-link':
        shutil.rmtree(frozen.root / 'mounts')
        (frozen.root / 'mounts').symlink_to(source)
    with pytest.raises(ScriptEnvironmentError):
        cache.load(frozen.digest)
    with pytest.raises(ScriptEnvironmentError):
        cache.capture({Path('/lib'): source})


def test_copy_time_source_mutation_does_not_publish_partial_object(environment, monkeypatch):
    source, cache = environment
    original = shutil.copytree

    def changing_copy(src, dst, *args, **kwargs):
        result = original(src, dst, *args, **kwargs)
        if str(src) == str(source):
            (source / 'library.so').write_bytes(b'changed during copy')
        return result

    monkeypatch.setattr(shutil, 'copytree', changing_copy)
    with pytest.raises(ScriptEnvironmentError, match='捕获期间变化'):
        cache.capture({Path('/lib'): source})
    assert not [p for p in cache.root.iterdir() if p.is_dir()]


def test_special_file_is_rejected_without_opening_fifo(environment):
    source, cache = environment
    os.mkfifo(source / 'pipe')
    with pytest.raises(ScriptEnvironmentError, match='特殊文件'):
        cache.capture({Path('/lib'): source})
    assert not [p for p in cache.root.iterdir() if p.is_dir()]


def test_frozen_shell_mounts_only_snapshots_even_when_host_executable_is_gone(environment, tmp_path):
    source, cache = environment
    executable = tmp_path / 'python'
    executable.write_bytes(b'executable fixture')
    skill = tmp_path / 'skill'
    skill.mkdir()
    (skill / 'run.py').write_text('print("完成")')
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    frozen = cache.capture({Path('/lib'): source, executable: executable})
    executable.unlink()
    shell = SkillShell(workspace, skill, (ScriptRuntime('python', executable),))
    argv = shell.command('python run.py', frozen_environment=cache.load(frozen.digest))
    mounts = [(argv[i + 1], argv[i + 2]) for i, item in enumerate(argv) if item == '--ro-bind']
    assert (str(frozen.mounts()[executable]), str(executable)) in mounts
    assert (str(frozen.mounts()[Path('/lib')]), '/lib') in mounts
    assert ('/lib', '/lib') not in mounts
    assert (str(executable), str(executable)) not in mounts
    assert '--unshare-all' in argv and '--clearenv' in argv
    incomplete = cache.capture({Path('/lib'): source})
    with pytest.raises(SkillShellError, match='不回退宿主'):
        shell.command('python run.py', frozen_environment=incomplete)


@pytest.mark.skipif(os.environ.get('PERSONAL_AI_TEST_SHELL_REPLAY') != '1',
                    reason='需要宿主机 Bubblewrap 命名空间')
def test_actual_frozen_interpreter_runs_after_fixture_sources_are_deleted(tmp_path):
    import re
    import subprocess

    binary = Path('/bin/sh').resolve(strict=True)
    listing = subprocess.run(['ldd', str(binary)], capture_output=True, text=True, check=True, timeout=10)
    sources = tmp_path / 'original-runtime'
    sources.mkdir()
    executable = sources / 'shell'
    shutil.copy2(binary, executable)
    mounts = {executable: executable}
    libraries = set()
    for item in re.findall(r'(/[^\s()]+)', listing.stdout):
        library = Path(item)
        target = Path('/') / library.parts[1]
        directory = sources / library.parts[1]
        destination = directory / library.relative_to(target)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(library, destination)
        mounts[target] = directory
        if target not in {Path('/lib'), Path('/lib64')}:
            libraries.add(target)
    # 夹具的系统库是此测试解释器的完整依赖集，不缩小生产SkillShell的挂载范围。
    if Path('/lib') not in mounts:
        mounts[Path('/lib')] = sources / 'lib'
        mounts[Path('/lib')].mkdir()
    cache = ScriptEnvironmentCache(tmp_path / 'cache')
    frozen = cache.capture(mounts)
    shutil.rmtree(sources)
    skill = tmp_path / 'skill'
    skill.mkdir()
    (skill / 'run.sh').write_text("printf '冻结执行成功\n'\n")
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    shell = SkillShell(workspace, skill, (ScriptRuntime('fixture', executable, tuple(sorted(libraries))),))
    command = shell.command('fixture run.sh', frozen_environment=cache.load(frozen.digest))
    result = subprocess.run(command, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert result.stdout == '冻结执行成功\n'


def test_timestamp_change_is_not_reused_as_an_identical_python_environment(environment):
    source, cache = environment
    first = cache.capture({Path('/lib'): source})
    library = source / 'library.so'
    info = library.stat()
    os.utime(library, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
    second = cache.capture({Path('/lib'): source})
    assert first.digest != second.digest
    assert (first.mounts()[Path('/lib')] / 'library.so').stat().st_mtime_ns == info.st_mtime_ns
    assert (second.mounts()[Path('/lib')] / 'library.so').stat().st_mtime_ns == info.st_mtime_ns + 1_000_000_000


def test_copy_failure_cleans_staging_without_publishing(environment, monkeypatch):
    source, cache = environment

    def fail(*args, **kwargs):
        raise OSError('fixture disk failure')

    monkeypatch.setattr(shutil, 'copytree', fail)
    with pytest.raises(ScriptEnvironmentError, match='捕获失败'):
        cache.capture({Path('/lib'): source})
    assert not [p for p in cache.root.iterdir() if p.is_dir()]


def test_runtime_inventory_matches_all_interpreter_mounts(tmp_path):
    skill = tmp_path / 'skill'
    skill.mkdir()
    (skill / 'run.py').write_text('print("完成")')
    workspace = tmp_path / 'work'
    workspace.mkdir()
    executable = tmp_path / 'python'
    executable.write_bytes(b'fixture')
    library = tmp_path / 'stdlib'
    library.mkdir()
    shell = SkillShell(workspace, skill, (ScriptRuntime('python', executable, (library,)),
                                        ScriptRuntime('python3', executable, (library,))))
    seen = {}
    for runtime in shell.runtimes:
        command = shell.command(f'{runtime.name} run.py')
        seen.update({Path(command[i + 2]): Path(command[i + 1]).resolve()
                     for i, word in enumerate(command) if word == '--ro-bind'
                     and command[i + 2] != str(skill)})
    assert shell.runtime_sources() == seen


@pytest.mark.skipif(os.geteuid() == 0, reason='此用例验证普通用户的不可读权限')
def test_unreadable_unexecutable_file_keeps_denial_and_source_metadata(environment):
    import json

    source, cache = environment
    private = source / 'private-helper'
    private.write_bytes(b'not available to the runtime')
    private.chmod(0)
    try:
        frozen = cache.capture({Path('/lib'): source})
        node = frozen.mounts()[Path('/lib')] / 'private-helper'
        assert node.stat().st_size == 0 and node.stat().st_mode & 0o777 == 0
        with pytest.raises(PermissionError):
            node.read_bytes()
        manifest = json.loads((frozen.root / 'manifest.json').read_bytes())
        assert manifest['mounts'][0]['inaccessible_sources']['private-helper']['size'] == private.stat().st_size
        assert cache.load(frozen.digest) == frozen
        node.chmod(0o600)
        with pytest.raises(ScriptEnvironmentError):
            cache.load(frozen.digest)
    finally:
        private.chmod(0o600)


@pytest.mark.skipif(os.geteuid() == 0, reason='此用例验证普通用户的不可读权限')
def test_execute_only_file_is_not_replaced_with_placeholder(environment):
    source, cache = environment
    executable = source / 'execute-only'
    executable.write_bytes(b'original executable')
    executable.chmod(0o100)
    try:
        with pytest.raises(ScriptEnvironmentError, match='可执行但不可读取'):
            cache.capture({Path('/lib'): source})
        assert not [p for p in cache.root.iterdir() if p.is_dir()]
    finally:
        executable.chmod(0o600)
