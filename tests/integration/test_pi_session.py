import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from personal_ai.adapters.pi.model import PiModelAdapter
from personal_ai.adapters.pi.runner import PiRunner
from personal_ai.application.runtime_service import RuntimeService
from personal_ai.capabilities import ToolRegistry
from personal_ai.domain.session import Message
from personal_ai.persistence.database import Store
from personal_ai.persistence.repositories.runtime import RuntimeStore
from personal_ai.runtime.context import compact_messages
from personal_ai.runtime.turn import ModelTurnRunner


def test_pi_runtime_reuses_history_until_compaction_rebuilds_worker(tmp_path):
    requests = []
    prefix = '```python\nvalue = "第一'
    suffix = '段"\n```'

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append(payload)
            text = f"第{len(requests)}次"
            output_limited = '测试输出上限' in str(payload['messages']) and '只输出紧接截断位置' not in str(payload['messages'])
            if output_limited:
                text = prefix
            elif '只输出紧接截断位置' in str(payload['messages']):
                text = suffix
            chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0,
                     'model': 'fixture', 'choices': [{'index': 0,
                     'delta': {'role': 'assistant', 'content': text},
                     'finish_reason': 'length' if output_limited else 'stop'}]}
            if output_limited:
                chunk['usage'] = {'prompt_tokens': 17, 'completion_tokens': 8, 'total_tokens': 25}
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            self.wfile.write(f'data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n'.encode())
            self.wfile.flush()

    state = tmp_path / 'state'
    (state / 'pi').mkdir(parents=True)
    (state / 'pi/models.json').write_text(json.dumps({'providers': {'fixture': {
        'api': 'openai-completions', 'baseUrl': 'http://127.0.0.1:0/v1', 'apiKey': 'fixture',
        'models': [{'id': 'fixture', 'contextWindow': 8192, 'maxTokens': 1024}],
    }}}))

    async def run(server_port):
        config = json.loads((state / 'pi/models.json').read_text())
        config['providers']['fixture']['baseUrl'] = f'http://127.0.0.1:{server_port}/v1'
        (state / 'pi/models.json').write_text(json.dumps(config))
        adapter = PiModelAdapter(PiRunner(state, 'fixture', 'fixture', None), reuse_session=True)
        runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
        task_id = runtime.create_task('测试会话压缩')
        session_id = runtime.create_session(task_id)
        turns = ModelTurnRunner(adapter, runtime, registry=ToolRegistry())
        try:
            runtime.append_message(session_id, Message('user', '第一个提示'))
            first = await turns.run(task_id, session_id, 1, runtime.messages(session_id))
            runtime.append_message(session_id, Message('assistant', first.turn.text))
            runtime.append_message(session_id, Message('user', '第二个提示'))
            second = await turns.run(task_id, session_id, 2, runtime.messages(session_id))
            runtime.append_message(session_id, Message('assistant', second.turn.text))
            raw_result = json.dumps({'status': 'ok', 'summary': '材料摘要', 'data': 'x' * 3000 + 'raw-only-tail'},
                                    ensure_ascii=False)
            runtime.append_message(session_id, Message('tool', raw_result, 'read', 'read-1'))
            projected, detail = compact_messages(runtime.messages(session_id), 3000)
            assert detail['tool_results_compacted'] == 1
            third = await turns.run(task_id, session_id, 3, projected, context_compacted=True)
            assert runtime.messages(session_id)[-1].content == raw_result
            return first.turn.text, second.turn.text, third.turn.text
        finally:
            await adapter.close()

    async def run_over_budget():
        runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
        service = RuntimeService(runtime, lambda: PiModelAdapter(
            PiRunner(state, 'fixture', 'fixture', None), reuse_session=True))
        prompt = '材料' * 4500
        handle = await service.submit(prompt)
        result = await service.wait(handle.task_id)
        assert result.status == result.reason == 'context_limit'
        assert service.status(handle.task_id)['status'] == 'context_limit'
        assert runtime.messages(handle.session_id)[-1].content == prompt
        assert not runtime.artifacts(handle.task_id)
        call, = runtime.model_calls(handle.task_id)
        assert (call['status'], call['stop_reason'], call['tokens']) == ('blocked', 'context_limit', None)

        handle = await service.submit('测试输出上限')
        result = await service.wait(handle.task_id)
        assert result.status == result.reason == 'output_limit'
        assert service.status(handle.task_id)['usage']['reported_tokens'] == 25
        assert not runtime.artifacts(handle.task_id)
        call, = runtime.model_calls(handle.task_id)
        assert (call['stop_reason'], call['tokens']) == ('length', 25)
        partial = runtime.partial_response(handle.task_id)
        assert partial['complete'] is False and partial['available'] is True
        assert partial['content'] == prefix
        assert [message.content for message in runtime.messages(handle.session_id) if message.role == 'assistant'] == [prefix]
        assert RuntimeStore(Store(tmp_path / 'tickets.sqlite3')).partial_response(handle.task_id) == partial
        resumed = await service.continue_output(handle.task_id, call['id'])
        assert resumed.session_id == handle.session_id
        finished = await service.wait(handle.task_id)
        assert finished.status == 'completed' and finished.text == prefix + suffix
        artifact, = runtime.artifacts(handle.task_id)
        assert runtime.read_artifact(handle.task_id, artifact['id'])['content'] == finished.text
        assert len(runtime.model_calls(handle.task_id)) == 2

    with ThreadingHTTPServer(('127.0.0.1', 0), Model) as model:
        Thread(target=model.serve_forever, daemon=True).start()
        assert asyncio.run(run(model.server_port)) == ('第1次', '第2次', '第3次')
        asyncio.run(run_over_budget())
    assert len(requests) == 5
    second, third = [request['messages'] for request in requests[1:3]]
    assert '测试输出上限' in str(requests[3]['messages'])
    assert any(message['role'] == 'assistant' for message in second)
    assert not any(message['role'] == 'assistant' for message in third)
    third_prompt = json.dumps(third, ensure_ascii=False)
    assert 'truncated' in third_prompt and '材料摘要' in third_prompt
    assert '第一个提示' in third_prompt and '第二个提示' in third_prompt
    assert 'raw-only-tail' not in third_prompt
    resumed_prompt = ''.join(part['text'] for part in requests[4]['messages'][-1]['content'])
    assert '[assistant]\n' + prefix in resumed_prompt
    assert json.dumps(prefix, ensure_ascii=False) in resumed_prompt
    assert '只返回尚未生成的续写片段' in resumed_prompt
    assert '只返回最终答案' not in resumed_prompt


def test_pi_session_events_do_not_reset_the_call_deadline(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import pytest

    from personal_ai.adapters.pi import runner as pi

    async def run():
        session = pi.PiSession(PiRunner(tmp_path, 'fixture', 'fixture', None), {})
        events = []

        async def read_event():
            if events:
                await asyncio.sleep(0.01)
            if len(events) < 30:
                return b'{"event": {"type": "tool_execution_end"}}\n'
            return b'{"text": "late result"}\n'

        async def drain():
            pass

        async def close():
            session.closed = True

        session.process = SimpleNamespace(
            stdin=SimpleNamespace(write=lambda _data: None, drain=drain),
            stdout=SimpleNamespace(readline=read_event),
        )
        monkeypatch.setattr(pi, 'PI_CALL_TIMEOUT', 0.1)
        monkeypatch.setattr(session, 'close', close)
        with pytest.raises(pi.WorkerError) as error:
            await session.run('测试', on_event=events.append)
        assert error.value.reason == 'timeout'
        assert session.closed and 0 < len(events) < 30

    asyncio.run(run())


def test_runtime_records_model_timeout_without_automatic_retry(tmp_path, monkeypatch):
    from personal_ai.adapters.pi.runner import WorkerError
    from personal_ai.interfaces.cli import format_runtime_status

    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        runner = PiRunner(tmp_path, 'fixture', 'fixture', None)
        calls = []

        async def time_out(prompt, **_):
            calls.append(prompt)
            raise WorkerError('Pi exceeded the per-call time limit', reason='timeout')

        monkeypatch.setattr(runner, 'run', time_out)
        service = RuntimeService(runtime, lambda: PiModelAdapter(runner))
        handle = await service.submit('测试模型超时')
        result = await service.wait(handle.task_id)
        status = service.status(handle.task_id)
        model_call, = runtime.model_calls(handle.task_id)
        assert len(calls) == 1
        assert (result.status, result.reason) == ('failed', 'model_timeout')
        assert (model_call['status'], model_call['stop_reason']) == ('failed', 'model_timeout')
        assert status['attempts'][0]['reason'] == 'model_timeout'
        assert status['artifacts'] == []
        assert '模型回合超时' in format_runtime_status(status)

    asyncio.run(run())


def test_pi_session_close_does_not_wait_forever_for_stderr(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from personal_ai.adapters.pi import runner as pi

    async def run():
        session = pi.PiSession(PiRunner(tmp_path, 'fixture', 'fixture', None), {})
        stopped = asyncio.Event()

        async def drain():
            pass

        async def wait():
            stopped.set()

        async def unread_stderr():
            await asyncio.Future()

        session.process = SimpleNamespace(
            returncode=0,
            stdin=SimpleNamespace(write=lambda _data: None, drain=drain, close=lambda: None),
            wait=wait,
        )
        session._stderr_task = asyncio.create_task(unread_stderr())
        async def _finish(_awaitable, _timeout):
            raise TimeoutError
        monkeypatch.setattr(pi.asyncio, 'wait_for', _finish)
        await session.close()
        assert session.closed and session._stderr_task is None

    asyncio.run(run())
