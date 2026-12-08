"""双侧脚本评测使用真实Pi与隔离工具，本地模型端点仅验证工程接线。"""
import asyncio
import json
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from zipfile import ZipFile

import pytest

from personal_ai.adapters.pi.runner import PiRunner
from personal_ai.artifacts import export_evaluation
from personal_ai.artifacts.script_environment import ScriptEnvironmentCache
from personal_ai.artifacts.script_inputs import capture_script_inputs
from personal_ai.evaluation.environment import replay_environment
from personal_ai.evaluation.runner import Evaluations, RuntimeCase, RUBRIC
from personal_ai.persistence.database import Store, StateConflict
from personal_ai.runtime.script_environment import script_launcher_identity
from personal_ai.skills.package import PackageFile, SkillPackage


@pytest.mark.skipif(os.environ.get('PERSONAL_AI_TEST_SHELL_REPLAY') != '1', reason='需要宿主机Bubblewrap')
@pytest.mark.parametrize('case_count', [1, 2])
def test_two_arms_freeze_runtime_inputs_and_review_actual_files(tmp_path, monkeypatch, case_count,
                                                               small_script_runtime, node_script_environment_sources):
    sources, _ = node_script_environment_sources
    cache = ScriptEnvironmentCache(tmp_path / 'script-environments')
    frozen = cache.capture(sources)
    node = next(path for path in sources if path.name == 'node')
    environment = replay_environment() | {'script_runtime': {'digest': frozen.digest,
        'launcher': script_launcher_identity(), 'runtimes': [{'name': 'node', 'executable': str(node), 'libraries': []}]}}
    source = tmp_path / 'original.txt'
    source.write_text('原始冻结材料')
    evidence = tmp_path / 'evidence.txt'
    evidence.write_text('只有原始输入才有的验收事实')
    binary = tmp_path / 'figure.bin'
    binary.write_bytes(b'\0\xff')
    content, manifest, failure = capture_script_inputs([source, evidence, binary])
    from hashlib import sha256
    options = {'script_environment': environment,
               'initial_workspace': {'content': None, 'manifest': [], 'sha256': None, 'failure': None},
               'input_snapshot': {'content': content, 'manifest': [item | {'mount_source': 'snapshot'} for item in manifest], 'sha256': sha256(content).hexdigest(), 'failure': failure},
               'input_paths': {str(source): 'input.txt', str(evidence): 'evidence.txt', str(binary): 'figure.bin'}}
    script_options = [options]
    if case_count == 2:
        source.write_text('第二案例独立材料')
        evidence.write_text('第二个案例的验收依据')
        second_raw, second_manifest, second_failure = capture_script_inputs([source, evidence, binary])
        script_options.append(options | {'input_snapshot': {'content': second_raw,
            'manifest': [item | {'mount_source': 'snapshot'} for item in second_manifest],
            'sha256': sha256(second_raw).hexdigest(), 'failure': second_failure}})
    source.write_text('不应读取当前材料')
    evidence.write_text('不应发送当前验收依据')
    script = b"import fs from 'node:fs'; fs.writeFileSync('deliverables/report.md', fs.readFileSync(process.argv[2]));"
    packages = {label: SkillPackage((PackageFile('SKILL.md', b'# Guide'), PackageFile('run.mjs', script),
                                    PackageFile('version.txt', label.encode()))) for label in ('baseline', 'candidate')}
    monkeypatch.setattr(ScriptEnvironmentCache, 'capture', lambda *a, **k: pytest.fail('回放不得重新捕获'))
    requests, reviews = [], []

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append(payload)
            text = json.dumps(payload['messages'], ensure_ascii=False)
            if '脚本工作目录是 ' not in text:
                reviews.append(text)
                delta, finish = {'role': 'assistant', 'content': '{"verdict":"pass","findings":[]}'}, 'stop'
            elif any(item.get('role') == 'tool' for item in payload['messages']):
                delta, finish = {'role': 'assistant', 'content': '脚本完成'}, 'stop'
            else:
                root = re.search(r'本次冻结 Skill 的相对资源路径以 ([^ ]+) 为基准', text).group(1)
                workspace = root.rsplit('/', 1)[0]
                delta, finish = {'role': 'assistant', 'tool_calls': [{'index': 0, 'id': 'script', 'type': 'function',
                    'function': {'name': 'bash', 'arguments': json.dumps({'command': f'node run.mjs {workspace}/input.txt'})}}]}, 'tool_calls'
            chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0, 'model': 'fixture',
                     'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]}
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            self.wfile.write(f'data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n'.encode())
            self.wfile.flush()

    with ThreadingHTTPServer(('127.0.0.1', 0), Model) as server:
        folder = tmp_path / 'pi'
        folder.mkdir()
        (folder / 'models.json').write_text(json.dumps({'providers': {'fixture': {'api': 'openai-completions',
            'baseUrl': f'http://127.0.0.1:{server.server_port}/v1', 'apiKey': 'fixture',
            'models': [{'id': 'fixture', 'contextWindow': 16000, 'maxTokens': 1024}]}}}))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        store = Store(tmp_path / 'state.sqlite3')
        evaluations = Evaluations(store)
        number = evaluations.submit({}, 'fixture', 'test', 1)
        runner = PiRunner(tmp_path, 'fixture', 'fixture', None)
        cases = [(RuntimeCase(name=f'脚本对照{i}', packet=f'运行脚本交付报告{i}', shell=True), 'regression')
                 for i in range(case_count)]

        async def compare():
            await evaluations.compare(number, cases, runner, 'fixture', '# Guide', '# Guide', ['old', 'new'],
                contexts=[([], [], {'memory_ids': [], 'wiki_versions': []}) for _ in cases], check_context=lambda *_: None,
                checks='报告包含原始材料', budget=None,
                manifest={'rubric': RUBRIC, 'runtime_persona': '使用中文',
                          'tools': [{'name': 'read', 'case_tools': {str(i + 1): ['read', 'bash'] for i in range(case_count)}}]},
                skill_packages=packages, script_replays=script_options, total_call_limit=4 * case_count, allow_artifact_revision=False,
                replay_limits={'tool_calls': 1, 'tool_proposals': 1})
        finish_call = store.finish_call
        interrupted = []

        def interrupt(call_id, *args, **kwargs):
            with store.session() as db:
                stage = db.execute('SELECT stage FROM model_calls WHERE id=?', (call_id,)).fetchone()[0]
            finish_call(call_id, *args, **kwargs)
            if stage == 'Execution' and not interrupted:
                interrupted.append(call_id)
                raise StateConflict('工程注入：脚本回包提交后中断')

        monkeypatch.setattr(store, 'finish_call', interrupt)
        try:
            with pytest.raises(StateConflict, match='脚本回包提交后中断'):
                asyncio.run(compare())
            before = len(requests)
            original_paths = options['input_paths']
            options['input_paths'] = original_paths | {str(source): 'renamed.txt'}
            with pytest.raises(StateConflict, match='派发额度已变化'):
                asyncio.run(compare())
            assert len(requests) == before
            options['input_paths'] = original_paths
            monkeypatch.setattr(store, 'finish_call', finish_call)
            asyncio.run(compare())
            assert len(requests) == 6 * case_count and len(reviews) == 2 * case_count
            assert all('脚本最终交付快照' in text for text in reviews)
            assert all('原始脚本材料' in text and 'figure.bin' in text and 'binary_not_inspected' in text
                       for text in reviews)
            assert all('不应发送当前验收依据' not in text for text in reviews)
            assert sum('只有原始输入才有的验收事实' in text for text in reviews) == 2
            assert all('只有原始输入才有的验收事实' not in json.dumps(request, ensure_ascii=False)
                       for request in requests if '脚本工作目录是 ' in json.dumps(request, ensure_ascii=False))
            assert sum('原始冻结材料' in text for text in reviews) == 2
            if case_count == 2:
                assert sum('第二案例独立材料' in text for text in reviews) == 2
                assert sum('第二个案例的验收依据' in text for text in reviews) == 2
                assert all(('第二案例独立材料' in text) == ('第二个案例的验收依据' in text) for text in reviews)
            with store.session() as db:
                payload = json.loads(db.execute('SELECT payload FROM evaluations WHERE id=?', (number,)).fetchone()[0])
                assert db.execute('SELECT count(*) FROM model_calls').fetchone()[0] == 4 * case_count
            assert set(payload['cases'][0]['script_artifacts']) == {'a', 'b'}
            exported = export_evaluation(evaluations.get(number), tmp_path / 'review')
            for index in range(1, case_count + 1):
                expected = '原始冻结材料' if index == 1 else '第二案例独立材料'
                for label in ('a', 'b'):
                    with ZipFile(exported / f'case-{index}' / f'script-{label}.zip') as archive:
                        assert archive.read('report.md').decode() == expected
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize('problem', ['count', 'revision', 'followup', 'tools', 'missing'])
def test_invalid_script_comparison_contract_stops_before_dispatch(tmp_path, problem):
    store = Store(tmp_path / 'state.sqlite3')
    evaluations = Evaluations(store)
    number = evaluations.submit({}, 'fixture', 'test', 1)
    cases = [(RuntimeCase(name='原任务', packet='原目标', shell=True,
                          followups=['后续'] if problem == 'followup' else []), 'regression')]
    packages = {label: SkillPackage((PackageFile('SKILL.md', ('# ' + label).encode()),))
                for label in ('baseline', 'candidate')}
    options = [{}] if problem != 'count' else []
    with pytest.raises(StateConflict):
        asyncio.run(evaluations.compare(number, cases, None, 'fixture', '# baseline', '# candidate', ['old', 'new'],
            contexts=[([], [], {})], check_context=lambda *_: pytest.fail('不得进入派发'),
            checks='原标准', budget=None, skill_packages=packages, script_replays=options,
            allow_artifact_revision=problem == 'revision',
            manifest={'runtime_persona': '中文', 'tools': [] if problem == 'tools' else
                      [{'name': 'read', 'case_tools': {'1': ['read', 'bash']}}]}))
    with store.session() as db:
        assert db.execute('SELECT count(*) FROM model_calls').fetchone()[0] == 0
