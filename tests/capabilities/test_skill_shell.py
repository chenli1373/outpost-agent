import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import sysconfig

import pytest

from personal_ai.capabilities.skill_shell import ScriptRuntime, SkillShell, SkillShellError


@pytest.fixture
def shell(tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    skill = tmp_path / 'skill'
    skill.mkdir()
    (skill / 'script.mjs').write_text('console.log("ok")')
    node = Path(__file__).resolve().parents[2] / 'node_modules/node/bin/node'
    return SkillShell(workspace, skill, (ScriptRuntime('node', node),))


def test_direct_argv_keeps_shell_substitution_literal(shell):
    script = shell.skill_root / 'script.mjs'
    command = shell.command(f'node {shlex.quote(str(script))} ' + shlex.quote('$(touch /tmp/escape)'))
    assert command[-1] == '$(touch /tmp/escape)'
    assert command[-3] == str(shell.runtimes[0].executable.resolve())
    assert '-c' not in command
    assert '--clearenv' in command
    assert '--unshare-all' in command


@pytest.mark.parametrize('command', ['node -e "console.log(1)"', 'python3 x.py', 'bash x.sh',
                                     'node', 'node "unfinished', ''])
def test_reject_unconfigured_runtime_and_inline_code(shell, command):
    with pytest.raises(SkillShellError):
        shell.command(command)


def test_reject_script_outside_frozen_package(shell):
    outside = shell.workspace / 'script.mjs'
    outside.write_text('console.log("outside")')
    with pytest.raises(SkillShellError, match='固定'):
        shell.command(f'node {outside}')
    (shell.skill_root / 'escape.mjs').symlink_to(outside)
    with pytest.raises(SkillShellError, match='固定'):
        shell.command(f'node {shell.skill_root / "escape.mjs"}')


def test_reject_compound_shell_command(shell):
    with pytest.raises(SkillShellError, match='管道'):
        shell.command(f'node {shell.skill_root / "script.mjs"} && pwd')


def test_reject_directory_as_file_authorization(shell):
    restricted = SkillShell(shell.workspace, shell.skill_root, shell.runtimes, (shell.skill_root,))
    with pytest.raises(SkillShellError, match='普通文件'):
        restricted.command(f'node {shell.skill_root / "script.mjs"}')


@pytest.mark.skipif(os.environ.get('PERSONAL_AI_TEST_SHELL_REPLAY') != '1',
                    reason='需要宿主机 Bubblewrap 命名空间')
def test_actual_node_reads_only_authorized_material_and_writes_scratch(shell):
    material = shell.workspace.parent / 'allowed.txt'
    material.write_text('获准材料')
    hidden = shell.workspace.parent / 'private.txt'
    hidden.write_text('不得读取')
    script = shell.skill_root / 'script.mjs'
    script.write_text('''import fs from 'node:fs';
import assert from 'node:assert/strict';
assert.equal(fs.readFileSync(process.argv[2], 'utf8'), '获准材料');
assert.equal(fs.existsSync(process.argv[3]), false);
assert.equal(process.env.SKILL_TEST_SECRET, undefined);
assert.throws(() => fs.writeFileSync(import.meta.filename, '改写'), {code: 'EROFS'});
fs.writeFileSync('result.json', JSON.stringify({ok: true, cwd: process.cwd()}));
''')
    restricted = SkillShell(shell.workspace, shell.skill_root, shell.runtimes, (material,))
    command = restricted.command(shlex.join(['node', str(script), str(material), str(hidden)]))
    result = subprocess.run(command, capture_output=True, text=True, timeout=15,
                            env=dict(os.environ, SKILL_TEST_SECRET='synthetic-test-only'))
    assert result.returncode == 0, result.stderr
    assert json.loads((shell.workspace / 'result.json').read_text()) == {
        'ok': True, 'cwd': str(shell.workspace)}
    assert hidden.read_text() == '不得读取'


@pytest.mark.skipif(os.environ.get('PERSONAL_AI_TEST_SHELL_REPLAY') != '1',
                    reason='需要宿主机 Bubblewrap 命名空间')
def test_actual_python_uses_explicit_standard_library(shell):
    script = shell.skill_root / 'script.py'
    script.write_text("import json; from pathlib import Path; "
                      "Path('python.json').write_text(json.dumps({'ok': True}))")
    runtime = ScriptRuntime('python3', Path(sys.executable),
                            (Path(sysconfig.get_path('stdlib')),))
    isolated = SkillShell(shell.workspace, shell.skill_root, (runtime,))
    result = subprocess.run(isolated.command(shlex.join(['python3', str(script)])),
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert json.loads((shell.workspace / 'python.json').read_text()) == {'ok': True}


@pytest.mark.skipif(os.environ.get('PERSONAL_AI_TEST_SHELL_REPLAY') != '1',
                    reason='需要宿主机 Bubblewrap 命名空间')
@pytest.mark.parametrize('change', ['modify', 'delete', 'symlink'])
def test_actual_script_reads_frozen_copy_after_source_changes(shell, change):
    material = shell.workspace.parent / 'mutable.txt'
    material.write_text('快照前')
    frozen = shell.workspace.parent / 'frozen-copy.txt'
    frozen.write_text('快照前')
    script = shell.skill_root / 'read.mjs'
    script.write_text("""import fs from 'node:fs';
fs.writeFileSync('result.txt', fs.readFileSync(process.argv[2], 'utf8'));
""")
    restricted = SkillShell(shell.workspace, shell.skill_root, shell.runtimes, (material,))
    command = restricted.command(shlex.join(['node', str(script), str(material)]),
                                input_copies={material: frozen})
    if change == 'modify':
        material.write_text('源文件后来变化')
    else:
        material.unlink()
        if change == 'symlink':
            hidden = shell.workspace.parent / 'unapproved.txt'
            hidden.write_text('未授权内容')
            material.symlink_to(hidden)
    result = subprocess.run(command, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert (shell.workspace / 'result.txt').read_text() == '快照前'


def test_read_authorization_cannot_be_replaced_with_symlink(shell):
    source = shell.workspace.parent / 'input.txt'
    target = shell.workspace.parent / 'other.txt'
    target.write_text('未授权')
    source.symlink_to(target)
    restricted = SkillShell(shell.workspace, shell.skill_root, shell.runtimes, (source,))
    with pytest.raises(SkillShellError, match='普通文件'):
        restricted.command(f'node {shell.skill_root / "script.mjs"}')


def test_readonly_input_cannot_be_shadowed_by_writable_workspace(shell):
    source = shell.workspace / 'input.txt'
    source.write_text('只读')
    restricted = SkillShell(shell.workspace, shell.skill_root, shell.runtimes, (source,))
    with pytest.raises(SkillShellError, match='可写工作目录'):
        restricted.command(f'node {shell.skill_root / "script.mjs"}')


def test_relative_script_uses_frozen_package_but_arguments_keep_workspace(shell):
    (shell.workspace / 'script.mjs').write_text('throw Error("不得执行工作区同名脚本")')
    command = shell.command('node script.mjs input.json output.html')
    assert command[-3:] == (str(shell.skill_root / 'script.mjs'), 'input.json', 'output.html')
    assert command[command.index('--chdir') + 1] == str(shell.workspace)
    assert command == shell.command(f'node {shell.skill_root / "script.mjs"} input.json output.html')


def test_relative_script_cannot_escape_frozen_package(shell):
    (shell.workspace / 'outside.mjs').write_text('console.log("outside")')
    with pytest.raises(SkillShellError, match='固定'):
        shell.command('node ../workspace/outside.mjs')


@pytest.mark.parametrize('command,reason', [
    ('cd /private-token && node script.mjs --help', '删除 cd'),
    ('ls /private-token', '命令首项必须'),
    ('/usr/bin/node script.mjs', '运行时绝对路径'),
    ('node', '缺少包内脚本路径'),
    ('node --help', '脚本路径之后'),
])
def test_rejection_explains_correctable_syntax_without_echoing_arguments(shell, command, reason):
    from personal_ai.policy import PolicyReview
    from personal_ai.capabilities.registry import ToolRegistry
    from personal_ai.domain.calls import ToolCall
    review = PolicyReview(skill_shell=shell).review(
        ToolCall('script', 'bash', {'command': command}), ToolRegistry().get('bash'))
    assert not review.allowed
    assert review.reason.startswith('skill_script_command_rejected:')
    assert reason in review.reason
    assert '/private-token' not in review.reason


def test_environment_failure_is_distinct_from_command_rejection(shell):
    from dataclasses import replace
    from personal_ai.policy import PolicyReview
    from personal_ai.capabilities.registry import ToolRegistry
    from personal_ai.domain.calls import ToolCall
    missing = replace(shell, runtimes=(ScriptRuntime('node', shell.workspace / 'missing-runtime'),))
    review = PolicyReview(skill_shell=missing).review(
        ToolCall('script', 'bash', {'command': 'node script.mjs'}), ToolRegistry().get('bash'))
    assert not review.allowed
    assert review.reason.startswith('skill_script_environment_unavailable:')
    assert str(shell.workspace) not in review.reason


@pytest.mark.parametrize('mapping', ['missing', 'extra', 'writable'])
def test_frozen_mounts_preserve_exact_scope_and_readonly_sources(shell, mapping):
    material = shell.workspace.parent / 'input.txt'
    material.write_text('输入')
    frozen = shell.workspace / 'copy.txt' if mapping == 'writable' else shell.workspace.parent / 'copy.txt'
    frozen.write_text('输入')
    restricted = SkillShell(shell.workspace, shell.skill_root, shell.runtimes, (material,))
    copies = {material: frozen}
    if mapping == 'missing':
        copies.clear()
    elif mapping == 'extra':
        copies[shell.workspace.parent / 'unauthorized.txt'] = frozen
    with pytest.raises(SkillShellError):
        restricted.command('node script.mjs', input_copies=copies)
