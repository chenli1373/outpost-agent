"""脚本回放执行器工程验证；不代表候选发布或供应商模型验收。"""

import asyncio
import base64
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import re
from threading import Thread
from zipfile import ZipFile

import pytest

from personal_ai.adapters.pi.runner import PiRunner, WorkerError
from personal_ai.domain.session import Message
from personal_ai.evaluation.environment import replay_environment
from personal_ai.evaluation.read_replay import ReadReplay
from personal_ai.skills.package import PackageFile, SkillPackage


def package():
    return SkillPackage((PackageFile('SKILL.md', b'---\nname: replay-test\ndescription: test\n---\n# Test'),
                         PackageFile('run.mjs', b"""import fs from 'node:fs';
import assert from 'node:assert/strict';
assert.equal(fs.existsSync('deliverables/seen'), false);
if (fs.existsSync('cache/seed.bin')) {
    assert.deepEqual(fs.readFileSync('cache/seed.bin'), Buffer.from([0,255,17]));
    assert.equal(fs.statSync('cache/empty').isDirectory(), true);
    fs.writeFileSync('cache/seed.bin', 'modified inside replay');
}
const source = fs.readFileSync(process.argv[2]);
assert.throws(() => fs.writeFileSync(process.argv[2], 'changed'), {code: 'EROFS'});
assert.throws(() => fs.writeFileSync(import.meta.filename, 'changed'), {code: 'EROFS'});
fs.writeFileSync('deliverables/seen', source);
fs.writeFileSync('deliverables/binary.bin', Buffer.from([0,255,1]));
console.log('ok');
""")))


@pytest.mark.parametrize('case', ['package', 'bash', 'read', 'write', 'outputs', 'namespace'])
def test_script_replay_requires_explicit_frozen_contract(tmp_path, case):
    options = dict(skill_package=package(), tool_names=('read', 'bash'), script_environment={})
    files = {}
    if case == 'package':
        options['skill_package'] = None
    elif case in {'bash', 'read'}:
        options['tool_names'] = (case,)
    elif case == 'write':
        options['tool_names'] = ('read', 'bash', 'write')
    elif case == 'outputs':
        options['output_files'] = ('report.md',)
    elif case == 'namespace':
        files['.skill-work/input'] = 'conflict'
    with pytest.raises(ValueError):
        ReadReplay(PiRunner(tmp_path, 'fixture', 'fixture', None), files, [], **options)


@pytest.mark.parametrize('change', ['current', 'manifest'])
def test_script_environment_mismatch_prevents_dispatch(tmp_path, monkeypatch, change):
    value = {'test': 'frozen'}
    frozen = {'manifest': value, 'digest': sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()}
    current = dict(frozen)
    if change == 'current':
        current['digest'] = 'changed'
    else:
        frozen['manifest'] = {'test': 'tampered'}
    monkeypatch.setattr('personal_ai.evaluation.read_replay.replay_environment', lambda: current)
    replay = ReadReplay(PiRunner(tmp_path, 'fixture', 'fixture', None), {}, [], skill_package=package(),
                        tool_names=('read', 'bash'), script_environment=frozen)
    with pytest.raises(WorkerError) as error:
        asyncio.run(replay.run('任务', on_dispatch=lambda: pytest.fail('不应派发')))
    assert error.value.reason == 'replay_environment_changed'
    assert not list(tmp_path.glob('skill-read-*'))


@pytest.mark.skipif(os.environ.get('PERSONAL_AI_TEST_SHELL_REPLAY') != '1', reason='需要宿主机Bubblewrap')
@pytest.mark.parametrize('failure', [None, 'missing', 'denied'])
@pytest.mark.parametrize('seeded', [False, True])
@pytest.mark.parametrize('frozen_binary', [False, True])
def test_real_pi_script_replays_use_independent_workspaces_and_frozen_outputs(tmp_path, failure, seeded, frozen_binary, small_script_runtime, node_script_environment_sources, monkeypatch):
    (tmp_path / 'pi').mkdir()
    workspaces = []
    requests = []
    initial = None
    input_options = {}
    input_files = {'input.txt': '冻结输入\r\n'}
    expected_input = '冻结输入\r\n'.encode()
    if frozen_binary:
        from personal_ai.artifacts.script_inputs import capture_script_inputs
        source = tmp_path / 'original-input.bin'
        expected_input = bytes([0, 255, 13, 10, 17])
        source.write_bytes(expected_input)
        raw, manifest, problem = capture_script_inputs([source])
        input_options = {'input_snapshot': {'content': raw, 'sha256': sha256(raw).hexdigest(),
            'manifest': [item | {'mount_source': 'snapshot'} for item in manifest], 'failure': problem},
            'input_paths': {str(source): 'input.txt'}}
        input_files = {}
        source.unlink()
    if seeded:
        from personal_ai.artifacts.script_outputs import capture_script_outputs
        original = tmp_path / 'original'
        (original / 'cache/empty').mkdir(parents=True)
        (original / 'cache/seed.bin').write_bytes(bytes([0, 255, 17]))
        raw, manifest, failure_reason = capture_script_outputs(original, include_directories=True)
        initial = {'content': raw, 'manifest': manifest, 'sha256': sha256(raw).hexdigest(), 'failure': failure_reason}

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append(payload)
            results = [m for m in payload['messages'] if m.get('role') == 'tool']
            transcript = json.dumps(payload['messages'], ensure_ascii=False)
            if not results and failure != 'missing':
                root = re.search(r'脚本工作目录是 ([^，]+)', transcript).group(1)
                workspace = Path(root).parents[1]
                workspaces.append(workspace)
                if seeded:
                    assert (Path(root) / 'cache/seed.bin').read_bytes() == bytes([0, 255, 17])
                    assert not (workspace / 'cache').exists()
                command = 'ls /' if failure == 'denied' else f'node run.mjs {workspace}/input.txt'
                delta, finish = {'role': 'assistant', 'tool_calls': [{
                    'index': 0, 'id': 'script', 'type': 'function', 'function': {
                        'name': 'bash', 'arguments': json.dumps({'command': command})}}]}, 'tool_calls'
            elif len(results) == 1 and failure is None and not frozen_binary:
                root = re.search(r'脚本工作目录是 ([^，]+)', transcript).group(1)
                delta, finish = {'role': 'assistant', 'tool_calls': [{
                    'index': 0, 'id': 'read-output', 'type': 'function', 'function': {
                        'name': 'read', 'arguments': json.dumps({'path': str(Path(root) / 'deliverables/seen')})}}]}, 'tool_calls'
            else:
                if failure is None and not frozen_binary:
                    assert results[-1]['content'] == '冻结输入\r\n'
                delta, finish = {'role': 'assistant', 'content': '本地协议测试完成'}, 'stop'
            chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0,
                     'model': 'fixture', 'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]}
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            self.wfile.write(f'data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n'.encode())
            self.wfile.flush()
    with ThreadingHTTPServer(('127.0.0.1', 0), Model) as server:
        (tmp_path / 'pi/models.json').write_text(json.dumps({'providers': {'fixture': {
            'api': 'openai-completions', 'baseUrl': f'http://127.0.0.1:{server.server_port}/v1', 'apiKey': 'fixture',
            'models': [{'id': 'fixture', 'contextWindow': 16000, 'maxTokens': 1024}]}}}))
        Thread(target=server.serve_forever, daemon=True).start()
        from personal_ai.artifacts.script_environment import ScriptEnvironmentCache
        from personal_ai.runtime.script_environment import script_launcher_identity
        sources, _ = node_script_environment_sources
        cache = ScriptEnvironmentCache(tmp_path / 'script-environments')
        snapshot = cache.capture(sources)
        executable = next(path for path in sources if path.name == 'node')
        frozen = json.loads(json.dumps(replay_environment()))
        frozen['script_runtime'] = {'digest': snapshot.digest, 'launcher': script_launcher_identity(),
            'runtimes': [{'name': 'node', 'executable': str(executable), 'libraries': []}]}
        # 两次回放都只能加载原对象；任何重新捕获当前宿主的行为都使测试失败。
        monkeypatch.setattr(ScriptEnvironmentCache, 'capture',
                            lambda *args, **kwargs: pytest.fail('回放不得捕获当前宿主环境'))
        archives = []
        async def run():
            for _ in range(2):
                replay = ReadReplay(PiRunner(tmp_path, 'fixture', 'fixture', None), input_files,
                    [Message('user', '执行脚本并交付文件')], skill_package=package(),
                    tool_names=('read', 'bash'), script_environment=frozen, initial_workspace=initial, **input_options)
                if failure:
                    with pytest.raises(WorkerError) as error:
                        await replay.run('执行脚本并交付文件')
                    assert error.value.reason == ('replay_script_output_missing' if failure == 'missing' else 'replay_tool_failed')
                    assert replay.script_artifacts == []
                else:
                    result = await replay.run('执行脚本并交付文件')
                    assert result.text == '本地协议测试完成'
                    artifact, = replay.script_artifacts
                    raw = base64.b64decode(artifact['archive_base64'])
                    assert sha256(raw).hexdigest() == artifact['sha256']
                    with ZipFile(BytesIO(raw)) as archive:
                        assert archive.read('seen') == expected_input
                        assert archive.read('binary.bin') == bytes([0, 255, 1])
                    archives.append(raw)
        try:
            asyncio.run(run())
        finally:
            server.shutdown()
    assert requests
    if seeded:
        assert (original / 'cache/seed.bin').read_bytes() == bytes([0, 255, 17])
    if failure != 'missing':
        assert len(set(workspaces)) == 2
        assert all(not path.exists() for path in workspaces)
    if failure is None:
        assert archives[0] == archives[1]



def test_restore_script_workspace_checks_manifest_and_keeps_scope(tmp_path):
    from personal_ai.artifacts.script_outputs import capture_script_outputs
    from personal_ai.evaluation.script_workspace import restore_script_workspace
    source = tmp_path / 'source'
    (source / 'cache/empty').mkdir(parents=True)
    (source / 'cache/input.bin').write_bytes(b'\x00\xff')
    raw, manifest, failure = capture_script_outputs(source, include_directories=True)
    snapshot = {'content': raw, 'manifest': manifest, 'sha256': sha256(raw).hexdigest(), 'failure': failure}
    target = tmp_path / 'replay'
    restore_script_workspace(snapshot, target)
    assert (target / 'cache/input.bin').read_bytes() == b'\x00\xff'
    assert (target / 'cache/empty').is_dir()
    snapshot['manifest'][0]['sha256'] = 'tampered'
    with pytest.raises(ValueError, match='清单'):
        restore_script_workspace(snapshot, tmp_path / 'bad')
    assert not (tmp_path / 'bad').exists()


@pytest.mark.parametrize('bad_name', ['../escape', '/absolute', 'cache/../escape'])
def test_restore_script_workspace_rejects_bad_archive_member(tmp_path, bad_name):
    from personal_ai.evaluation.script_workspace import restore_script_workspace
    from zipfile import ZIP_STORED, ZipInfo
    archive = BytesIO()
    with ZipFile(archive, 'w') as bundle:
        info = ZipInfo(bad_name)
        info.compress_type = ZIP_STORED
        bundle.writestr(info, b'bad')
    raw = archive.getvalue()
    snapshot = {'content': raw, 'manifest': [{'path': bad_name, 'bytes': 3, 'sha256': sha256(b'bad').hexdigest()}],
                'sha256': sha256(raw).hexdigest(), 'failure': None}
    with pytest.raises(ValueError):
        restore_script_workspace(snapshot, tmp_path / 'bad')


@pytest.mark.parametrize('kind', ['digest', 'failure', 'missing_fields'])
def test_invalid_initial_workspace_stops_before_model_dispatch(tmp_path, kind):
    snapshot = {'content': b'invalid', 'manifest': [], 'sha256': 'wrong', 'failure': None}
    if kind == 'failure':
        snapshot['failure'] = 'script_output_byte_limit'
    elif kind == 'missing_fields':
        snapshot = {}
    replay = ReadReplay(PiRunner(tmp_path, 'fixture', 'fixture', None), {}, [Message('user', '执行')],
        skill_package=package(), tool_names=('read', 'bash'), script_environment=replay_environment() | {'script_runtime': {'digest': 'unused'}},
        initial_workspace=snapshot)
    with pytest.raises(WorkerError) as error:
        asyncio.run(replay.run('执行', on_dispatch=lambda: pytest.fail('坏快照不能派发模型')))
    assert error.value.reason == 'replay_workspace_snapshot_invalid'
    assert not list(tmp_path.glob('skill-read-*'))


def test_workspace_restore_rejects_existing_destination(tmp_path):
    from personal_ai.evaluation.script_workspace import restore_script_workspace
    target = tmp_path / 'existing'
    target.mkdir()
    (target / 'keep').write_bytes(b'original')
    with pytest.raises(FileExistsError):
        restore_script_workspace({'content': None, 'manifest': [], 'sha256': None, 'failure': None}, target)
    assert (target / 'keep').read_bytes() == b'original'


@pytest.mark.parametrize('case', ['link', 'duplicate', 'parent_file', 'oversize', 'member_hash'])
def test_workspace_recovery_rejects_untrusted_zip_before_writing(tmp_path, monkeypatch, case):
    from zipfile import ZipInfo, ZIP_STORED
    from personal_ai.artifacts import script_outputs
    from personal_ai.evaluation.script_workspace import restore_script_workspace
    archive = BytesIO()
    manifest = []
    names = ['a', 'a'] if case == 'duplicate' else ['a', 'a/child'] if case == 'parent_file' else ['a']
    with ZipFile(archive, 'w') as bundle:
        for name in names:
            info = ZipInfo(name)
            info.compress_type = ZIP_STORED
            info.external_attr = (0o120600 if case == 'link' else 0o100600) << 16
            # ZIP库会为重复成员给出警告；保留该坏输入用于越界/冲突回归。
            if case == 'duplicate' and manifest:
                with pytest.warns(UserWarning, match='Duplicate'):
                    bundle.writestr(info, b'payload')
            else:
                bundle.writestr(info, b'payload')
            manifest.append({'path': name, 'bytes': 7, 'sha256': sha256(b'payload').hexdigest()})
    raw = archive.getvalue()
    if case == 'oversize':
        monkeypatch.setattr(script_outputs, 'SCRIPT_OUTPUT_BYTES', 3)
    if case == 'member_hash':
        manifest[0]['sha256'] = 'mismatched'
    with pytest.raises(ValueError):
        restore_script_workspace({'content': raw, 'manifest': manifest, 'sha256': sha256(raw).hexdigest(),
                                  'failure': None}, tmp_path / 'destination')
    assert not (tmp_path / 'destination').exists()


@pytest.mark.parametrize('change', ['changed', 'unavailable'])
def test_script_environment_is_rechecked_before_accepting_results(tmp_path, monkeypatch, change):
    from personal_ai.domain.calls import ModelTurn
    from personal_ai.persistence.database import StateConflict

    value = {'test': 'frozen'}
    frozen = {'manifest': value, 'digest': sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()}
    frozen['script_runtime'] = {'digest': 'unused'}
    finished = False
    checks = []

    def environment():
        checks.append(finished)
        if finished:
            if change == 'unavailable':
                raise StateConflict('运行时文件已不可读')
            return frozen | {'digest': 'changed'}
        return frozen

    async def send(self, messages, tools):
        nonlocal finished
        finished = True
        return ModelTurn(text='工程夹具已完成', tokens=17, tokens_partial=True)

    monkeypatch.setattr('personal_ai.evaluation.read_replay.replay_environment', environment)
    monkeypatch.setattr('personal_ai.evaluation.read_replay.PiModelAdapter.send', send)
    replay = ReadReplay(PiRunner(tmp_path, 'fixture', 'fixture', None), {}, [], skill_package=package(),
                        tool_names=('read', 'bash'), script_environment=frozen)
    with pytest.raises(WorkerError) as failure:
        asyncio.run(replay.run('任务'))
    assert checks == [False, True]
    assert failure.value.reason == 'replay_environment_' + change
    assert failure.value.tokens == 17 and failure.value.tokens_partial
    assert replay.outputs == {} and replay.script_artifacts == []
    assert not list(tmp_path.glob('skill-read-*'))


def test_legacy_script_fingerprint_cannot_recapture_current_host(tmp_path):
    replay = ReadReplay(PiRunner(tmp_path, 'fixture', 'fixture', None), {}, [],
                        skill_package=package(), tool_names=('read', 'bash'),
                        script_environment=replay_environment())
    with pytest.raises(WorkerError) as failure:
        asyncio.run(replay.run('原任务', on_dispatch=lambda: pytest.fail('缺少冻结对象不可派发')))
    assert failure.value.reason == 'replay_script_environment_unavailable'
    assert not list(tmp_path.glob('skill-read-*'))


@pytest.mark.parametrize('change', ['missing', 'launcher'])
def test_original_runtime_unavailable_never_dispatches_or_recaptures(tmp_path, monkeypatch, change):
    from personal_ai.artifacts.script_environment import ScriptEnvironmentCache
    from personal_ai.runtime.script_environment import script_launcher_identity

    frozen = replay_environment()
    launcher = script_launcher_identity()
    if change == 'launcher':
        launcher = launcher | {'sha256': 'changed'}
    frozen['script_runtime'] = {'digest': 'a' * 64, 'launcher': launcher,
        'runtimes': [{'name': 'node', 'executable': '/original/node', 'libraries': []}]}
    monkeypatch.setattr(ScriptEnvironmentCache, 'capture',
                        lambda *args, **kwargs: pytest.fail('不得重新捕获宿主环境'))
    replay = ReadReplay(PiRunner(tmp_path, 'fixture', 'fixture', None), {}, [],
                        skill_package=package(), tool_names=('read', 'bash'), script_environment=frozen)
    with pytest.raises(WorkerError) as failure:
        asyncio.run(replay.run('原目标', on_dispatch=lambda: pytest.fail('缺失或变化时不得派发模型')))
    assert failure.value.reason == 'script_environment_unavailable'
    assert replay.outputs == {} and replay.script_artifacts == []
    assert not list(tmp_path.glob('skill-read-*'))
