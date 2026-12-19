"""本地模型替身 + 真实 Pi / 断网 gVisor / 办公镜像。"""
import asyncio
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shlex
from threading import Thread
from zipfile import ZipFile

import pytest

from personal_ai.artifacts import export_runtime_artifact
from personal_ai.adapters.pi.model import PiModelAdapter
from personal_ai.adapters.pi.runner import PiRunner
from personal_ai.capabilities import PI_TOOL_BINDINGS
from personal_ai.persistence.database import Store
from personal_ai.persistence.repositories.runtime import RuntimeStore
from personal_ai.policy import PermissionBroker, PolicyReview
from personal_ai.policy.smart import office_profile
from personal_ai.runtime import Message, RuntimeService
from personal_ai.runtime.docker_sandbox import DockerSandbox
from personal_ai.skills.library import SkillLibrary

pytestmark = pytest.mark.skipif(os.getenv('OUTPOST_TEST_OFFICE') != '1', reason='需要本地办公镜像和已安装的办公 Skill')


@pytest.mark.parametrize('kind, spec', [
    ('pdf', {'paragraphs': ['中文报告', '2026 Outpost'], 'output': '报告.pdf'}),
    ('docx', {'title': '实验报告', 'paragraphs': ['样本 A'], 'table': [['类型', '数量'], ['甲', 3]], 'output': '报告.docx'}),
    ('xlsx', {'rows': [['区域', '销售额'], ['华北', 160], ['华南', 200], ['合计', '']], 'cells': {'B4': '=SUM(B2:B3)'},
              'expect': {'B4': 360}, 'chart': '区域销售额', 'output': '销售.xlsx'}),
])
def test_office_pi(tmp_path, kind, spec):
    state = tmp_path / 'state'
    (state / 'pi').mkdir(parents=True)
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    runtime = RuntimeStore(Store(state / 'tickets.sqlite3'))
    library = SkillLibrary(runtime.store)
    source = next(item for item in library.discover_local_sources() if item['alias'] == kind)
    installed = library.install_local(source['directory'], for_invocation=True)
    version = installed['version']
    library.trial_document(version)
    resources = library.runtime_resources(version)
    sandbox = DockerSandbox.from_environment(state=state)
    assert sandbox.office_image
    policy = PolicyReview(allowed_roots=(workspace,), skill_root=resources['root'],
                          skill_read_paths=resources['files'], docker_sandbox=sandbox)
    requests = []

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append(payload)
            if any(item.get('role') == 'tool' for item in payload['messages']):
                delta, finish = {'role': 'assistant', 'content': '本地夹具结束'}, 'stop'
            else:
                command = 'python scripts/outpost.py ' + shlex.quote(json.dumps(spec, ensure_ascii=False, separators=(',', ':')))
                if kind == 'xlsx' and not step:
                    command = f'cd {shlex.quote(str(workspace))} && {command}'
                delta, finish = {'role': 'assistant', 'tool_calls': [{
                    'index': 0, 'id': 'script-call', 'type': 'function', 'function': {
                        'name': 'bash', 'arguments': json.dumps({'command': command, 'timeout': 120})},
                }]}, 'tool_calls'
            chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0,
                     'model': 'fixture', 'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]}
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            self.wfile.write(f'data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n'.encode())

    with ThreadingHTTPServer(('127.0.0.1', 0), Model) as model:
        (state / 'pi/models.json').write_text(json.dumps({'providers': {'fixture': {
            'api': 'openai-completions', 'baseUrl': f'http://127.0.0.1:{model.server_port}/v1', 'apiKey': 'fixture',
            'models': [{'id': 'fixture', 'contextWindow': 16000, 'maxTokens': 1024}],
        }}}))
        Thread(target=model.serve_forever, daemon=True).start()
        try:
            for step in range(2):
                task = runtime.create_task('离线办公', skill_scope='installed', skill_version=version)
                session = runtime.create_session(task)
                request = Message('user', '运行办公脚本')
                runtime.append_message(session, request)
                permission = PermissionBroker()
                files = [str(original)] if step else None
                expiry = datetime.now(timezone.utc) + timedelta(minutes=5)
                if kind == 'xlsx' and not step:
                    profile = office_profile(sandbox, library)
                    runtime.project_permission_mode('smart', profile=profile)
                    permission.authorize({'document.read'}, expires_at=expiry,
                                         read_files=[str(resources['root'] / 'SKILL.md')])
                    runtime.set_permission(task, permission)
                    service = RuntimeService(runtime, lambda: pytest.fail('unexpected dispatch'),
                                             policy_factory=lambda: policy, permission_factory=PermissionBroker)
                    permission = service._approve_office(task, session, permission, profile['packages'][kind], [])
                    assert permission.smart_command
                else:
                    permission.authorize({'shell.command', 'document.read'} if step else {'shell.command'},
                                         expires_at=expiry, read_files=files, skill_scripts=True)
                    runtime.set_permission(task, permission)
                adapter = PiModelAdapter(PiRunner(state, 'fixture', 'fixture', None, session_cwd=workspace))
                adapter.bind_runtime(task_id=task, session_id=session, runtime=runtime, policy=policy, permission=permission)

                async def run():
                    try:
                        return await adapter.send([request], PI_TOOL_BINDINGS)
                    finally:
                        await adapter.close()

                asyncio.run(run())
                assert len(requests) == 2 * (step + 1)
                call, = runtime.tool_calls(task)
                messages = [x['content'] for x in requests[-1]['messages'] if x.get('role') == 'tool']
                assert call['status'] == 'ok', ' '.join(messages) or str(call)
                assert 'verified' in str(messages)
                if kind == 'xlsx' and not step:
                    assert 'A2:B3' in str(messages) and '纵向柱状图' in str(messages)
                assert sandbox.status()['status'] == 'standby'
                artifact, = runtime.artifacts(task)
                exported = export_runtime_artifact(runtime.read_artifact(task, artifact['id']), tmp_path / f'export-{step}')
                with ZipFile(exported) as bundle:
                    content = bundle.read(spec['output'])
                    if kind == 'docx':
                        assert '报告-预览.pdf' in bundle.namelist()
                if step:
                    assert original.read_bytes() == before and content != before
                    assert runtime.script_input_snapshot(task, call['id'])['manifest'][0]['bytes'] == len(before)
                else:
                    original = workspace / spec['output']
                    original.write_bytes(content)
                    before = content
                    spec = {'inputs': [f'/inputs/file-001.{kind}'], 'output': original.name, **{
                        'docx': {'replace': {'样本 A': '样本 B'}}, 'pdf': {'rotate': 90},
                        'xlsx': {'cells': {'B2': 4}, 'expect': {'B4': 204}}}[kind]}
        finally:
            model.shutdown()


def test_office_data_and_validation(tmp_path):
    from personal_ai.capabilities import ToolRegistry
    from personal_ai.runtime.docker_sandbox import DockerSandboxTurn
    from personal_ai.runtime.office import OfficeInputs, freeze_delivery

    state = tmp_path / 'state'
    state.mkdir()
    library = SkillLibrary(Store(state / 'tickets.sqlite3'))
    sandbox = DockerSandbox.from_environment(state=state)

    async def execute(kind, specs, materials):
        source = next(item for item in library.discover_local_sources() if item['alias'] == kind)
        installed = library.install_local(source['directory'], for_invocation=True)
        resources = library.runtime_resources(installed['version'])
        policy = PolicyReview(allowed_roots=(tmp_path,), skill_root=resources['root'],
                              skill_read_paths=resources['files'], docker_sandbox=sandbox)
        broker = PermissionBroker()
        broker.authorize({'shell.command', 'document.read'}, skill_scripts=True,
                         read_files=[*map(str, resources['files']), *map(str, materials)],
                         expires_at=datetime.now(timezone.utc) + timedelta(minutes=5))
        inputs = OfficeInputs.capture(policy, broker, ToolRegistry().get('read'))
        turn = DockerSandboxTurn(sandbox, state, office_inputs=inputs)
        results = []
        try:
            for i, spec in enumerate(specs):
                dest = tmp_path / f'{kind}-{i}'
                dest.mkdir()
                argv = policy._bash({'command': 'python scripts/outpost.py ' + shlex.quote(json.dumps(spec))}).office_argv
                result = await turn.run(argv, timeout=90, authorize=lambda: broker.skill_scripts, on_started=None,
                                        collect=lambda directory: freeze_delivery(directory, dest))
                results.append(result)
        finally:
            await turn.close()
        return results

    a, b = tmp_path / 'a.csv', tmp_path / 'b.csv'
    a.write_text('项目,数量\n甲,1\n乙,2\n')
    b.write_text('项目,数量\n甲,1\n甲,4\n')
    ok, bad = asyncio.run(execute('xlsx', [
        {'inputs': ['/inputs/file-001.csv', '/inputs/file-002.csv'], 'clean': True, 'group': '项目',
         'sum': '数量', 'expect': {'B2': 2, 'B3': 5}, 'output': '合并.xlsx'},
        {'cells': {'B2': '=1/0'}, 'output': '错误.xlsx'},
    ], [a, b]))
    assert ok.exit_code == 0, ok.output
    assert bad.exit_code != 0 and 'errors_found' in bad.output, bad.output
    assert not list((tmp_path / 'xlsx-1').iterdir())

    # 使用扫描版 PDF 夹具验证容器中的中文和英文 OCR 依赖。
    import subprocess
    sample = tmp_path / 'scan.pdf'
    subprocess.run(['gs', '-q', '-dSAFER', '-dBATCH', '-dNOPAUSE', '-sDEVICE=pdfimage24', '-r120',
                    '-g1400x400', f'-sOutputFile={sample}', '-c',
                    '/Helvetica findfont 80 scalefont setfont 40 100 moveto (OUTPOST 2026) show showpage'],
                   check=True)
    read, merge = asyncio.run(execute('pdf', [
        {'inputs': ['/inputs/file-001.pdf'], 'ocr': True},
        {'inputs': ['/inputs/file-001.pdf', '/inputs/file-001.pdf'], 'pages': [1], 'output': '合并.pdf'},
    ], [sample]))
    assert read.exit_code == 0 and '2026' in read.output, read.output
    assert merge.exit_code == 0 and json.loads(merge.output)['pages'] == 2, merge.output
