"""本地协议夹具验证真实Pi/Bubblewrap，不作为真实模型业务验收。"""

import asyncio
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from zipfile import ZipFile
from threading import Thread

import pytest

from personal_ai.artifacts import export_runtime_artifact
from personal_ai.adapters.pi.model import PiModelAdapter
from personal_ai.adapters.pi.runner import PiRunner
from personal_ai.capabilities import PI_TOOL_BINDINGS
from personal_ai.persistence.database import Store
from personal_ai.persistence.repositories.runtime import RuntimeStore
from personal_ai.policy import PermissionBroker, PolicyReview
from personal_ai.runtime import Message
from personal_ai.skills.script_evidence import (freeze_script_evidence, read_script_evidence,
                                               script_replay_options, verify_script_reads)


@pytest.mark.skipif(os.environ.get('PERSONAL_AI_TEST_SHELL_REPLAY') != '1',
                    reason='需要宿主机 Bubblewrap 命名空间')
@pytest.mark.parametrize('script_grant', [False, True])
@pytest.mark.parametrize('relative_script', [False, True])
def test_native_bash_runs_installed_script_only_with_explicit_grant(tmp_path, script_grant, relative_script, small_script_runtime):
    state = tmp_path / 'state'
    (state / 'pi').mkdir(parents=True)
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    secret = workspace / '.env'
    secret.write_text('SYNTHETIC_TEST_SECRET=hidden')
    material = workspace / 'input.txt'
    material.write_text('批准的输入')
    skill = tmp_path / 'skill'
    skill.mkdir()
    script = skill / 'run.mjs'
    script.write_text('''import fs from 'node:fs';
import assert from 'node:assert/strict';
assert.equal(fs.existsSync(process.argv[2]), false);
assert.equal(fs.readFileSync(process.argv[3], 'utf8'), '批准的输入');
assert.throws(() => fs.writeFileSync(process.argv[3], '不应覆盖'), {code: 'EROFS'});
fs.writeFileSync('deliverables/result.md', '脚本输出');
fs.mkdirSync('deliverables/images', {recursive:true});
fs.writeFileSync('deliverables/images/plot.bin', Buffer.from([0, 255, 17]));
fs.writeFileSync('intermediate.txt', '不应交付');
console.log('脚本已完成');
''')
    requests = []
    frozen_directories = []

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append(payload)
            results = [message for message in payload['messages'] if message.get('role') == 'tool']
            if len(results) == 1:
                if script_grant:
                    transcript = json.dumps(payload, ensure_ascii=False)
                    assert f'交付目录的绝对路径是 {workspace / ".skill-work" / str(task) / "deliverables"}' in transcript
                    assert f'read 工具的相对路径以 {workspace}' in transcript
                delta, finish = {'role': 'assistant', 'tool_calls': [{
                    'index': 0, 'id': 'read-output', 'type': 'function', 'function': {
                        'name': 'read', 'arguments': json.dumps({'path': str(workspace / '.skill-work' / str(task) / 'deliverables' / 'result.md')})},
                }]}, 'tool_calls'
            elif results:
                delta, finish = {'role': 'assistant', 'content': '本地夹具结束'}, 'stop'
            else:
                delta, finish = {'role': 'assistant', 'tool_calls': [{
                    'index': 0, 'id': 'script-call', 'type': 'function', 'function': {
                        'name': 'bash', 'arguments': json.dumps({'command': f'node {script.name if relative_script else script} {secret} {material}'})},
                }]}, 'tool_calls'
            chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0,
                     'model': 'fixture', 'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]}
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            self.wfile.write(f'data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n'.encode())
            self.wfile.flush()

    with ThreadingHTTPServer(('127.0.0.1', 0), Model) as model:
        (state / 'pi/models.json').write_text(json.dumps({'providers': {'fixture': {
            'api': 'openai-completions', 'baseUrl': f'http://127.0.0.1:{model.server_port}/v1', 'apiKey': 'fixture',
            'models': [{'id': 'fixture', 'contextWindow': 16000, 'maxTokens': 1024}],
        }}}))
        Thread(target=model.serve_forever, daemon=True).start()
        runtime = RuntimeStore(Store(state / 'tickets.sqlite3'))
        task = runtime.create_task('隔离运行Skill脚本', skill_scope='installed', skill_version='fixture')
        session = runtime.create_session(task)
        request = Message('user', '运行获准脚本')
        boundary = runtime.append_message(session, request)
        permission = PermissionBroker()
        permission.authorize({'shell.command', 'document.read'},
                             expires_at=datetime.now(timezone.utc) + timedelta(minutes=5), skill_scripts=script_grant,
                             read_files=frozenset({str(material), str(script)}))
        runtime.set_permission(task, permission)
        def mutate_after_review(allowed):
            directories = list(state.glob('skill-input-*'))
            if allowed and directories:
                frozen_directories.extend(directories)
                material.write_text('快照后被修改的宿主材料')

        adapter = PiModelAdapter(PiRunner(state, 'fixture', 'fixture', None, session_cwd=workspace),
                                 on_tool_review=mutate_after_review)
        policy = PolicyReview(allowed_roots=(workspace,), skill_root=skill)
        adapter.bind_runtime(task_id=task, session_id=session, runtime=runtime, policy=policy, permission=permission)

        async def run():
            try:
                return await adapter.send([request], PI_TOOL_BINDINGS)
            finally:
                await adapter.close()

        try:
            turn = asyncio.run(run())
        finally:
            model.shutdown()
    call, read_call = runtime.tool_calls(task)
    output = workspace / '.skill-work' / str(task) / 'deliverables' / 'result.md'
    if script_grant:
        assert call['status'] == 'ok', call
        inputs = runtime.script_input_snapshot(task, call['id'])
        assert inputs['failure'] is None
        assert all(item['mount_source'] == 'snapshot' for item in inputs['manifest'])
        assert frozen_directories
        assert all(not directory.exists() for directory in frozen_directories)
        assert [item['path'] for item in inputs['manifest']] == [str(material)]
        with ZipFile(__import__('io').BytesIO(inputs['content'])) as archive:
            assert archive.read(inputs['manifest'][0]['entry']) == '批准的输入'.encode()
        before = runtime.script_initial_workspace(task, call['id'])
        assert before['failure'] is None
        assert [item['path'] for item in before['manifest']] == ['deliverables/']
        with ZipFile(__import__('io').BytesIO(before['content'])) as initial:
            assert initial.namelist() == ['deliverables/']
        environment = runtime.script_execution_environment(task, call['id'])
        assert environment['script_runtime'] == runtime.script_runtime_binding(task)
        assert environment['script_runtime']['digest']
        assert environment['manifest']['executables']['node']['sha256']
        assert environment['manifest']['executables']['python']['sha256']
        assert environment['digest'] == __import__('hashlib').sha256(
            json.dumps(environment['manifest'], sort_keys=True).encode()).hexdigest()
        assert output.read_text() == '脚本输出'
        assert read_call['status'] == 'ok'
        artifact, = runtime.artifacts(task)
        frozen = runtime.read_artifact(task, artifact['id'])
        output.write_text('交付后修改工作文件')
        reply = runtime.complete_reply(task, session, turn.text, turn_detail={})
        with runtime.store.session() as db:
            evidence = freeze_script_evidence(db, reply, boundary_message_id=boundary)
            assert [item['tool_record_id'] for item in evidence['reads']] == [read_call['id']]
            options = script_replay_options(read_script_evidence(db, reply, evidence))
            verify_script_reads(db, reply, evidence, options, {})
        exported = export_runtime_artifact(frozen, tmp_path / 'export')
        with ZipFile(exported) as archive:
            assert set(archive.namelist()) == {'result.md', 'images/plot.bin'}
            assert archive.read('result.md') == '脚本输出'.encode()
            assert archive.read('images/plot.bin') == bytes([0, 255, 17])
        assert any(message.get('role') == 'tool' and message.get('content') == '脚本输出'
                   for message in requests[-1]['messages'])
    else:
        assert call['status'] == 'denied'
        assert runtime.script_runtime_binding(task) is None
        assert runtime.script_initial_workspace(task, call['id']) is None
        assert runtime.script_execution_environment(task, call['id']) is None
        assert runtime.artifacts(task) == []
        assert not output.exists()
        assert read_call['status'] == 'denied'
    assert secret.read_text() == 'SYNTHETIC_TEST_SECRET=hidden'
    assert material.read_text() == ('快照后被修改的宿主材料' if script_grant else '批准的输入')
    assert list(state.glob('skill-input-*')) == []

    assert runtime.permission_broker(task).read_files == frozenset({str(material), str(script)})
    assert runtime.permission_broker(task).read_roots == frozenset()
