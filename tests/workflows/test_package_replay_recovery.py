"""真实 Pi 文件工具与本地模型端点的中断恢复工程验证。"""

import asyncio
import json
from pathlib import Path
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from personal_ai.adapters.pi.runner import PiRunner
from personal_ai.evaluation.runner import Evaluations, RUBRIC, RuntimeCase, replay_tools
from personal_ai.persistence.database import StateConflict, Store
from personal_ai.skills.package import PackageFile, SkillPackage


def test_native_pi_recovers_committed_files_before_followup_without_repeating_calls(tmp_path, monkeypatch):
    requests = []

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append(payload)
            if not payload.get('tools'):
                delta = {'content': '{"verdict":"pass","findings":[]}'}
                finish = 'stop'
            elif any(message['role'] == 'tool' for message in payload['messages']):
                delta, finish = {'content': '已交付文件。'}, 'stop'
            else:
                followup = '追加定稿' in str(payload['messages'])
                name = 'edit' if followup else 'write'
                args = ({'path': 'report.md', 'edits': [{'oldText': '初稿', 'newText': '定稿'}]}
                        if followup else {'path': 'report.md', 'content': '冻结材料：初稿\n'})
                delta = {'tool_calls': [{'index': 0, 'id': 'fixture-' + name, 'type': 'function',
                                        'function': {'name': name, 'arguments': json.dumps(args)}}]}
                finish = 'tool_calls'
            chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0, 'model': 'fixture',
                     'choices': [{'index': 0, 'delta': {'role': 'assistant'} | delta, 'finish_reason': finish}],
                     'usage': {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2}}
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            self.wfile.write(f'data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n'.encode())

    with ThreadingHTTPServer(('127.0.0.1', 0), Model) as server:
        agent_dir = tmp_path / 'pi'
        agent_dir.mkdir()
        (agent_dir / 'models.json').write_text(json.dumps({'providers': {'fixture': {
            'api': 'openai-completions', 'baseUrl': f'http://127.0.0.1:{server.server_port}/v1', 'apiKey': 'fixture',
            'models': [{'id': 'fixture', 'contextWindow': 8192, 'maxTokens': 1024}],
        }}}))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            store = Store(tmp_path / 'state.sqlite3')
            evaluations = Evaluations(store)
            number = evaluations.submit({}, 'fixture', 'test', 1)
            packages = {name: SkillPackage((PackageFile('SKILL.md', b'# Guide'), PackageFile('template.md', text)))
                        for name, text in [('baseline', b'old'), ('candidate', b'new')]}
            cases = [(RuntimeCase(name='文件交付', packet='写出初稿 report.md', output_files=['report.md'],
                                  followups=['追加定稿']), 'regression')]
            runner = PiRunner(tmp_path, 'fixture', 'fixture', None)
            finish_call = store.finish_call
            interrupted = []

            def interrupt(call_id, *args, **kwargs):
                with store.session() as db:
                    stage = db.execute('SELECT stage FROM model_calls WHERE id=?', (call_id,)).fetchone()[0]
                finish_call(call_id, *args, **kwargs)
                if stage == 'Execution' and not interrupted:
                    interrupted.append(call_id)
                    raise StateConflict('已提交回包后中断')

            monkeypatch.setattr(store, 'finish_call', interrupt)

            async def compare():
                await evaluations.compare(number, cases, runner, 'fixture', '# Guide', '# Guide', ['old', 'new'],
                    contexts=[([], [], {'memory_ids': [], 'wiki_versions': []})],
                    check_context=lambda *_: None, checks='核对文件', budget=None,
                    manifest={'rubric': RUBRIC, 'runtime_persona': '使用中文', 'tools': replay_tools(cases)},
                    skill_packages=packages, replay_limits={'tool_calls': 2, 'tool_proposals': 2}, total_call_limit=6)

            with pytest.raises(StateConflict, match='已提交回包后中断'):
                asyncio.run(compare())
            with store.session() as db:
                snapshots = [json.loads(row[0]) for row in db.execute(
                    "SELECT replay_state FROM evaluation_package_calls WHERE stage='Execution' AND ordinal=0")]
            assert snapshots and all(item['outputs'] == {'report.md': '冻结材料：初稿\n'} for item in snapshots)
            # 重建服务层对象，恢复时不依赖原 ReadReplay 对象或已删除的临时目录。
            evaluations = Evaluations(Store(store.path))
            asyncio.run(compare())
            with store.session() as db:
                row = db.execute('SELECT payload FROM evaluations WHERE id=?', (number,)).fetchone()
                payload = json.loads(row[0])
                calls = db.execute('SELECT stop_reason,tokens FROM model_calls').fetchall()
                assert store.dispatch_budget(db, 'evaluation', number, 'package', 6) == {'used': 6, 'limit': 6}
            assert len(calls) == 6
            assert all(row['stop_reason'] == 'completed' and row['tokens'] > 0 for row in calls)
            reviews = [json.dumps(request['messages'], ensure_ascii=False) for request in requests if not request.get('tools')]
            assert len(reviews) == 2
            assert all('draft 来自实际交付文件' in review and '冻结材料：定稿' in review for review in reviews)
            assert all('已交付文件。' not in review and '回放产物' not in review for review in reviews)
            execution_requests = [request for request in requests if request.get('tools')]
            destinations = []
            for request in execution_requests:
                wire = json.dumps(request['messages'], ensure_ascii=False)
                assert '业务文件路径以当前隔离工作区为基准' in wire
                pattern = re.escape(str(tmp_path)) + r'/skill-read-[^/"\\]+/workspace/report\.md'
                target, = set(re.findall(pattern, wire))
                target = Path(target)
                assert target.parent.name == 'workspace' and target.name == 'report.md'
                destinations.append(target)
            assert len(set(destinations)) == 4
            assert len(requests) == 10  # 四次工具回合各两次HTTP请求，两次审查各一次。
            assert evaluations.get(number)['status'] == 'succeeded'
            case = payload['cases'][0]
            for label in ('a', 'b'):
                artifact = json.loads(case['artifacts'][label].split('回放产物\n', 1)[1])
                assert artifact == {'report.md': '冻结材料：定稿\n'}
                assert [trace['sequence'] for trace in case['tool_traces'][label]] == [0, 1]
                assert [call['tool'] for trace in case['tool_traces'][label] for call in trace['calls']] == ['write', 'edit']
        finally:
            server.shutdown()
            thread.join()
