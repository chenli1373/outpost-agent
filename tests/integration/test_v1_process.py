import ast
import asyncio
import json
import os
import pty
import re
import select
import shlex
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
import subprocess
import sys
import termios
from threading import Event, Thread
from time import monotonic, sleep

import httpx
import pytest

from personal_ai.adapters.pi.model import PiModelAdapter
from personal_ai.adapters.pi.runner import PI_AUTH_ERROR, PiRunner, WorkerError
from personal_ai.application.runtime_service import RuntimeService
from personal_ai.domain.session import Message
from personal_ai.interfaces.cli.status import format_runtime_status
from personal_ai.interfaces.http.api import create_app
from personal_ai.persistence.database import Store
from personal_ai.persistence.repositories.runtime import RuntimeStore
from personal_ai.policy import PermissionBroker
from personal_ai.policy.tool_review import PolicyReview
from personal_ai.skills.library import SkillLibrary


def _read_terminal_until(master, output, text, *, timeout=5):
    target = text.encode()
    deadline = monotonic() + timeout
    while target not in output:
        remaining = deadline - monotonic()
        assert remaining > 0 and select.select([master], [], [], remaining)[0], output.decode(errors='replace')
        output.extend(os.read(master, 8192))


def test_cli_background_watch_notifies_other_task_after_missing_detail(tmp_path):
    (tmp_path / 'api.token').write_text('local-test-token')
    polls = []

    class Tasks(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            path = self.path.partition('?')[0]
            status = 200
            if path == '/runtime/skills/diagnostics':
                payload = {'skill_directories_with_invalid_names': []}
            elif path == '/runtime/skills':
                payload = []
            elif path == '/runtime/models':
                status, payload = 404, {'detail': 'No model catalog in this fixture'}
            elif path == '/runtime/tasks':
                payload = [{'id': number, 'status': 'running', 'title': '后台任务'} for number in (7, 8)]
            else:
                assert path in ('/runtime/tasks/7', '/runtime/tasks/8'), path
                polls.append(int(path.rsplit('/', 1)[1]))
                if polls[-1] == polls[0]:
                    status, payload = 404, {'detail': 'Record not found'}
                else:
                    payload = {'id': polls[-1], 'status': 'completed'}
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

    root = Path(__file__).resolve().parents[2]
    with ThreadingHTTPServer(('127.0.0.1', 0), Tasks) as api:
        thread = Thread(target=api.serve_forever, daemon=True)
        thread.start()
        master, terminal = pty.openpty()
        termios.tcsetwinsize(terminal, (24, 80))
        command = [sys.executable, '-m', 'personal_ai', '--state', str(tmp_path),
                   '--port', str(api.server_port), 'runtime-chat']
        try:
            with subprocess.Popen(command, env={**os.environ, 'PYTHONPATH': str(root / 'src'), 'TERM': 'xterm-256color'},
                                  cwd=tmp_path, stdin=terminal, stdout=terminal, stderr=terminal) as cli:
                try:
                    output = bytearray()
                    _read_terminal_until(master, output, '输入你的问题或任务')
                    assert b'\x1b[23;1H' in output and b'\x1b[24;1H' in output
                    assert '模型未知'.encode() in output and '余额'.encode() not in output
                    termios.tcsetwinsize(terminal, (12, 42))
                    _read_terminal_until(master, output, '\x1b[12;1H')
                    os.write(master, b'/tasks\r')
                    _read_terminal_until(master, output, 'Session status')
                    os.write(master, b'\x1b')
                    _read_terminal_until(master, output, ' 已完成。用 /tasks ')
                    assert set(polls) == {7, 8} and len(polls) == 2
                    assert f'后台任务 #{polls[1]} 已完成'.encode() in output
                    os.write(master, b'\x1b')
                    output.clear()
                    _read_terminal_until(master, output, '输入你的问题或任务')
                    os.write(master, b'/exit\r')
                    exit_code = cli.wait(timeout=5)
                    while select.select([master], [], [], 0)[0]:
                        output.extend(os.read(master, 8192))
                    assert exit_code == 0, output.decode(errors='replace')
                finally:
                    if cli.poll() is None:
                        cli.terminate()
        finally:
            os.close(terminal)
            os.close(master)
            api.shutdown()
            thread.join()


def test_cli_service_and_real_pi_survive_client_exit(tmp_path, legacy_personal_skills):
    root = Path(__file__).resolve().parents[2]
    state = tmp_path / 'state'
    state.mkdir(mode=0o700)
    (state / 'pi').mkdir()
    models = state / 'pi/models.json'
    revoked_retry_prompt = '核对限流后冻结模型配置变化'
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    weekly = tmp_path / 'weekly'
    weekly.mkdir()
    mcp_enabled = os.getenv('PERSONAL_AI_TEST_MCP_REPLAY') == '1'
    mcp_capability = 'mcp:fixture:echo'
    mcp_alias = 'mcp_' + sha256(mcp_capability.encode()).hexdigest()[:32]
    mcp_args = []
    if mcp_enabled:
        from test_mcp import FAKE_SERVER

        config = tmp_path / 'mcp.json'
        config.write_text(json.dumps([{
            'name': 'fixture', 'version': '1', 'command': '/usr/bin/python3',
            'args': ['-u', '-c', FAKE_SERVER, str(state / 'api.token')], 'tools': {'echo': 'read'},
            'mounts': [path for path in ('/usr/bin/python3', '/usr/lib', '/lib', '/lib64') if Path(path).exists()],
        }]))
        mcp_args = ['--mcp-replay-config', str(config)]
    contacted, release = Event(), Event()
    model_calls = []
    skill_packets = []
    nested_skill_packets = []
    directory_skill_packets = []
    personal_skill_packets = []
    read_packets = []
    blocked_read_packets = []
    projected_read_packets = []
    discovery_packets = []
    resumed_skill_packets = []
    catalog_failure_packets = []
    hook_preview_ready, hook_file_authorized = Event(), Event()
    output_prefix = '```python\nvalue = "验收'
    output_suffix = '片段"\n```'

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            assert self.path == '/v1/chat/completions'
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            messages = json.dumps(payload['messages'], ensure_ascii=False)
            resumed_skill = '续接核对已激活的路径 Skill' in messages
            if resumed_skill:
                resumed_skill_packets.append(payload)
            if '运行工具用例' in messages and not resumed_skill:
                if '动态子目录用例' in messages:
                    discovery_packets.append(payload)
                repeated_skill_case = '按需 Skill 用例' in messages
                read_case = '运行工具用例 读取用例' in messages
                projected_read_case = '运行工具用例 批次裁剪用例' in messages
                if repeated_skill_case:
                    skill_packets.append(payload)
                if any(case in messages for case in ('运行工具用例 限定 Skill 用例', '普通目录限定 Skill 用例',
                                                     '工作树限定 Skill 用例')):
                    nested_skill_packets.append(payload)
                if '运行工具用例 目录备用名用例' in messages:
                    directory_skill_packets.append(payload)
                if '运行工具用例 个人优先 Skill 用例' in messages:
                    personal_skill_packets.append(payload)
                if read_case:
                    read_packets.append(payload)
                if '运行工具用例 批次停止用例' in messages:
                    blocked_read_packets.append(payload)
                if projected_read_case:
                    projected_read_packets.append(payload)
                has_tool_result = (len(skill_packets) == 4 if repeated_skill_case
                                   else any(message['role'] == 'tool' for message in payload['messages']))
                branch_page = '分页分支用例' in messages
                if branch_page:
                    has_tool_result = any(message['role'] == 'tool' and message['tool_call_id'] == 'branch-skill-page'
                                          for message in payload['messages'])
                if '中断用例' in messages and '[confirmation]' in messages:
                    assert '用户确认该操作成功' in messages
                    has_tool_result = True
                delta = {'role': 'assistant', 'content': '工具用例结束'}
                if read_case and len(read_packets) == 2:
                    hook_preview_ready.set()
                    assert hook_file_authorized.wait(10)
                    hook_file, = (state / 'hook-context').rglob('*.txt')
                    delta = {'role': 'assistant', 'tool_calls': [{
                        'index': 0, 'id': 'call-runtime-read-hook-file', 'type': 'function',
                        'function': {'name': 'read', 'arguments': json.dumps({'path': str(hook_file)})},
                    }]}
                if not has_tool_result and 'MCP 未授权用例' in messages:
                    assert all(tool['function']['name'] != mcp_alias for tool in payload.get('tools', ()))
                    has_tool_result = True  # Finish without dispatch to verify exposure.
                if not has_tool_result:
                    path = '../api.token' if '越界用例' in messages else 'draft.txt'
                    calls = {
                        '按需 Skill 用例': ('skill', {'name': 'short', 'arguments': '合成项目'}),
                        '普通目录限定 Skill 用例': ('skill', {'name': 'nested-discovery:discovered-reader'}),
                        '工作树限定 Skill 用例': ('skill', {'name': 'frontend:shared-reader'}),
                        '限定 Skill 用例': ('skill', {'name': 'frontend:nested-reader'}),
                        '个人优先 Skill 用例': ('skill', {'name': 'priority-reader'}),
                        '目录备用名用例': ('skill', {'name': 'double-folder'}),
                        '分页首页用例': ('skill', {'name': 'branch-reader'}),
                        '动态子目录用例': ('read', {'path': str(state / 'workspace-alias' / 'nested-discovery' / 'notes.]xt')}),
                        'MCP 读取用例': (mcp_alias, {'text': 'check-replay-input'}),
                        '读取用例': ('read', {'path': path}),
                        '批次停止用例': ('read', {'path': path}),
                        '命令用例': ('bash', {'command': 'pwd'}),
                        '中断用例': ('bash', {'command': 'pwd'}),
                        '编辑用例': ('edit', {'path': path, 'edits': [{'oldText': '草稿', 'newText': '修订稿'}]}),
                    }
                    tool, arguments = next((value for marker, value in calls.items() if marker in messages),
                                           ('write', {'path': path, 'content': '草稿'}))
                    if repeated_skill_case and len(skill_packets) == 3:
                        arguments = {'name': 'short', 'arguments': '另一组参数', 'offset': 1}
                    call_id = f'call-runtime-{tool}-{len(skill_packets)}' if repeated_skill_case else f'call-runtime-{tool}'
                    if branch_page:
                        match = re.search(r'offset=(\d+)', messages)
                        assert match is not None
                        tool, arguments = 'skill', {'name': 'branch-reader', 'offset': int(match[1])}
                        call_id = 'branch-skill-page'
                    delta = {'role': 'assistant', 'tool_calls': [{
                        'index': 0, 'id': call_id, 'type': 'function',
                        'function': {'name': tool, 'arguments': json.dumps(arguments)},
                    }]}
                    if projected_read_case:
                        delta['tool_calls'] = [{
                            'index': index, 'id': f'call-projected-read-{index}', 'type': 'function',
                            'function': {'name': 'read', 'arguments': json.dumps({'path': 'batch-long.txt'})},
                        } for index in range(5)]
                chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0, 'model': 'fixture',
                         'choices': [{'index': 0, 'delta': delta,
                                      'finish_reason': 'tool_calls' if 'tool_calls' in delta else 'stop'}]}
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                self.wfile.write(f'data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n'.encode())
                return
            prompt = str(payload['messages'][-1]['content'])
            if '核对 Skill 目录刷新故障' in prompt:
                catalog_failure_packets.append(payload)
            model_calls.append(prompt)
            refusal_marker = next((marker for marker in ('核对供应商上下文拒绝', '核对自动压缩供应商拒绝')
                                   if marker in prompt), None)
            if refusal_marker and sum(refusal_marker in call for call in model_calls) == 1:
                body = json.dumps({'error': {'code': 'context_length_exceeded', 'message': 'fixture private detail'}})
                self.send_response(400)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(body.encode())
                return
            if 'Reject credentials' in prompt:
                self.send_error(401, 'sensitive fixture from provider')
                return
            if 'Do not retry this 503' in prompt:
                self.send_error(503, 'sensitive fixture from provider')
                return
            if revoked_retry_prompt in prompt and sum(revoked_retry_prompt in call for call in model_calls) == 1:
                # 在首个请求已派发、重试尚未开始时变更冻结配置。
                config = json.loads(models.read_text())
                config['providers']['fixture']['models'][0]['contextWindow'] = 4096
                models.write_text(json.dumps(config))
                self.send_error(429, 'fixture capacity error')
                return
            if '核对持续过载后的最终失败' in prompt:
                self.send_error(529, 'fixture persistent capacity error')
                return
            if '核对供应商额度耗尽' in prompt:
                body = b'{"error":{"code":"insufficient_quota","message":"private quota detail"}}'
                self.send_response(429)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            for fault, status in (('核对限流后的用量', 429), ('核对过载后的用量', 529), ('核对网关故障后的用量', 502)):
                if fault in prompt and sum(fault in call for call in model_calls) == 1:
                    self.send_error(status, 'fixture capacity error')
                    return
            stream_failure = '核对供应商断流后的会话' in prompt
            interrupt_marker = '核对 Esc 中断后的会话'
            first_interrupt_prompt = (interrupt_marker in prompt
                                      and sum(interrupt_marker in call for call in model_calls) == 1)
            if stream_failure or first_interrupt_prompt:
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0, 'model': 'fixture',
                         'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': '已经显示的流式正文'},
                                      'finish_reason': None}]}
                self.wfile.write(f'data: {json.dumps(chunk)}\n\n'.encode())
                self.wfile.flush()
                if stream_failure:
                    failure = {'error': {'message': 'Connection error. fixture stream terminated'}}
                    self.wfile.write(f'data: {json.dumps(failure)}\n\n'.encode())
                    return
                contacted.set()
                release.wait(12)
                return
            contacted.set()
            if not release.wait(12):
                self.send_error(504)
                return
            text = ('{"verdict":"pass","findings":[]}' if '独立审查 Agent' in prompt
                    else '## Finding\nThe supported result is 2 [source A, line 1].')
            if '从保存的摘要继续核对' in prompt or ('较早对话摘要' in prompt and '核对自动压缩供应商拒绝' in prompt):
                text = '已按保存的摘要继续核对。'
            elif '核对供应商自动恢复的早期记录' in prompt:
                text = '供应商自动恢复的历史证据。' * 300
            elif '生成分支压缩夹具' in prompt:
                text = '较早的合成回复。' * 600
            if '中文交接摘要' in prompt or '用户指定的摘要重点' in prompt:
                if '核对摘要故障边界' in prompt:
                    self.send_error(400)
                    return
                assert '保留核对标识' in prompt or '供应商自动恢复的历史证据' in prompt
                text = '已保留核对标识和早期回复要点。'
            if '# 合成周报流程' in prompt:
                text = ('## 摘要\n- 完成本周记录核对。\n## 项目状态\n\n| 项目 | 状态 |\n| --- | --- |\n| 周报 | 草稿 |\n'
                        '## 本周进展\n### 完成记录核对\n已完成核对。\n## 风险\n\n| 风险 | 优先级 | 影响 |\n| --- | --- | --- |\n'
                        '| 无 | - | 当前记录未说明 |\n## 下一步\n- **继续核对交付结果**（P1）：完成后提交审阅。')
            finish_reason = 'stop'
            if '核对输出上限的最终观察' in prompt:
                if '只输出紧接截断位置' in prompt:
                    if '续写再次截断无正文' in prompt:
                        finish_reason, text = 'length', ''
                    else:
                        text = output_suffix
                else:
                    finish_reason, text = 'length', output_prefix
            chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0,
                     'model': 'fixture', 'choices': [{'index': 0,
                     'delta': {'role': 'assistant', 'content': text}, 'finish_reason': finish_reason}]}
            if '独立审查 Agent' not in prompt:
                chunk['usage'] = {'prompt_tokens': 17, 'completion_tokens': 8, 'total_tokens': 25}
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            self.wfile.write(f'data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n'.encode())

    class ModelServer(ThreadingHTTPServer):
        # The fixture may still have a request blocked on the model gate when the test exits.
        daemon_threads = True

    with ModelServer(('127.0.0.1', 0), Model) as model, socket.socket() as probe:
        Thread(target=model.serve_forever, daemon=True).start()
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
        probe.close()
        (state / 'pi/models.json').write_text(json.dumps({'providers': {'fixture': {
            'api': 'openai-completions', 'baseUrl': f'http://127.0.0.1:{model.server_port}/v1',
            'apiKey': 'fixture', 'models': [{'id': 'fixture', 'contextWindow': 32000, 'maxTokens': 1024}],
        }}}))

        def withdraw_at_dispatch():
            raise WorkerError('Authorization withdrawn before dispatch')

        runner = PiRunner(state, 'fixture', 'fixture', None)
        with pytest.raises(WorkerError, match='Authorization withdrawn before dispatch'):
            asyncio.run(runner.run('This packet must not reach the model', withdraw_at_dispatch))
        assert not contacted.is_set() and not model_calls

        async def check_provider_failures():
            session = await runner.open_session()
            try:
                for worker in (runner, session):
                    with pytest.raises(WorkerError) as failure:
                        await worker.run('Reject credentials')
                    assert failure.value.reason == 'provider_authentication'
                    assert str(failure.value) == PI_AUTH_ERROR
                    with pytest.raises(WorkerError) as unavailable:
                        await worker.run('Do not retry this 503')
                    assert unavailable.value.reason == 'provider_http_503'
                    assert str(unavailable.value) == '模型服务返回 HTTP 503'
            finally:
                await session.close()

        asyncio.run(check_provider_failures())
        assert all(sum(marker in prompt for prompt in model_calls) == 2
                   for marker in ('Reject credentials', 'Do not retry this 503'))
        assert len(model_calls) == 4
        model_calls.clear()

        async def check_runtime_authentication_failure():
            runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
            service = RuntimeService(runtime, lambda: PiModelAdapter(runner, reuse_session=True))
            handle = await service.submit('Reject credentials')
            result = await service.wait(handle.task_id)
            status = service.status(handle.task_id)
            call, = runtime.model_calls(handle.task_id)
            assert (result.status, result.reason) == ('failed', 'provider_authentication')
            assert (call['status'], call['stop_reason']) == ('failed', result.reason)
            assert status['attempts'][-1]['reason'] == result.reason
            assert not status['artifacts']
            assert '请检查当前供应商的 API 密钥' in format_runtime_status(status)
            assert 'sensitive fixture from provider' not in json.dumps(runtime.events(handle.task_id))

        asyncio.run(check_runtime_authentication_failure())
        assert len(model_calls) == 1
        model_calls.clear()

        settings = state / 'pi/settings.json'
        valid_settings = settings.read_text()
        invalid_settings = json.loads(valid_settings)
        invalid_settings['retry']['provider']['maxRetries'] = 1
        settings.write_text(json.dumps(invalid_settings))
        with pytest.raises(WorkerError, match='关闭 provider 重试'):
            asyncio.run(runner.run('Do not retry this 503'))
        assert not model_calls
        assert json.loads(settings.read_text()) == invalid_settings
        settings.write_text(valid_settings)

        command = [sys.executable, '-m', 'personal_ai', '--state', str(state), '--port', str(port)]
        env = {**os.environ, 'PYTHONPATH': str(root / 'src'), 'TERM': 'xterm-256color'}
        env.pop('DBUS_SESSION_BUS_ADDRESS', None)

        def cli(*args, input_text=None, cwd=None, timeout=5):
            return subprocess.run([*command, *args], env=env, capture_output=True, text=True,
                                  timeout=timeout, input=input_text, cwd=cwd)

        def wait(*args, status=None):
            deadline = monotonic() + 10
            while monotonic() < deadline:
                result = cli(*args)
                if result.returncode == 0:
                    payload = json.loads(result.stdout)
                    if status is None or payload['status'] == status:
                        return payload
                sleep(0.05)
            raise AssertionError(f'{args}: {result.stdout} {result.stderr}')

        # 在真实 Pi 结果入库前注入进程崩溃窗口；不依赖已禁用的自定义 shellPath。
        fault_gate = tmp_path / 'pause-tool-result'
        fault_marker = tmp_path / 'tool-result-received'
        service_entry = tmp_path / 'service-entry.py'
        service_entry.write_text("""
import asyncio
import json
import sys
import time
from pathlib import Path
from fastapi import HTTPException
from personal_ai.adapters.desktop import DesktopNotifications
from personal_ai.adapters.pi.model import PiModelAdapter
from personal_ai.application.runtime_service import RuntimeService
from personal_ai.__main__ import main
from personal_ai.domain.calls import ModelProviderError, ToolCall
from personal_ai.runtime import Message
from personal_ai.runtime.engine import AgentLoop
from personal_ai.skills.model_invocation import SkillInvocation

gate, marker = map(Path, sys.argv[1:3])
Path.home = classmethod(lambda cls: gate.parent / 'test-home')
del sys.argv[1:3]
original = PiModelAdapter._on_pi_event
original_bridge_environment = PiModelAdapter._bridge_environment
original_send = PiModelAdapter.send
original_catalog = SkillInvocation.refresh_catalog


async def send_with_fixture_failure(self, messages, *args, **kwargs):
    context_gate = gate.with_name('oversize-pi-context')
    if context_gate.exists():
        context_gate.unlink()
        messages = [Message('system', '合成上下文压力' * 1000), *messages]
    unknown_gate = gate.with_name('fail-continuation-with-unknown-result')
    if unknown_gate.exists():
        unknown_gate.unlink()
        self._runtime.record_tool_call(self._task_id, self._session_id, ToolCall('fixture-unknown-write', 'write'),
                                       model_call_id=self._model_call_id, status='dispatched', side_effect='filesystem')
        raise ModelProviderError('provider_connection')
    return await original_send(self, messages, *args, **kwargs)


PiModelAdapter.send = send_with_fixture_failure


def refresh_catalog(self):
    if self.task.get('goal') == '核对 Skill 目录刷新故障':
        raise ValueError('fixture catalog failure')
    return original_catalog(self)


SkillInvocation.refresh_catalog = refresh_catalog
original_service_init = RuntimeService.__init__
original_loop_init = AgentLoop.__init__
original_fork = RuntimeService.fork
original_sessions = RuntimeService.interactive_sessions
fail_session_search = gate.with_name('fail-session-search')

def list_sessions(self, **filters):
    if fail_session_search.exists() and filters.get('title_contains') == (
            fail_session_search.read_text(encoding='utf-8') or '选择器改'):
        fail_session_search.unlink()
        raise HTTPException(503, 'fixture session search unavailable')
    return original_sessions(self, **filters)

RuntimeService.interactive_sessions = list_sessions
original_summarize = RuntimeService.summarize
fail_summary_response = gate.with_name('fail-summary-response')

async def summarize_with_response_failure(self, task_id, **kwargs):
    result = await original_summarize(self, task_id, **kwargs)
    if result['changed'] and fail_summary_response.exists():
        fail_summary_response.unlink()
        raise HTTPException(503, 'fixture summary response unavailable after commit')
    return result

RuntimeService.summarize = summarize_with_response_failure
original_checkpoints = RuntimeService.context_checkpoint_metadata
fail_checkpoint_lookup = gate.with_name('fail-checkpoint-lookup')


def checkpoints_with_lookup_failure(self, task_id):
    if fail_checkpoint_lookup.exists():
        fail_checkpoint_lookup.unlink()
        raise HTTPException(503, 'fixture checkpoint lookup unavailable')
    return original_checkpoints(self, task_id)


RuntimeService.context_checkpoint_metadata = checkpoints_with_lookup_failure
original_history = RuntimeService.interactive_history
fail_readback = gate.with_name('fail-fork-readback')
missing_history = gate.with_name('missing-session-history')

def fork_with_readback_failure(self, *args, **kwargs):
    result = original_fork(self, *args, **kwargs)
    if fail_readback.exists():
        fail_readback.write_text(str(result.session_id))
    return result

def read_history(self, session_id):
    if missing_history.exists() and missing_history.read_text() == str(session_id):
        missing_history.unlink()
        raise HTTPException(404, 'fixture session missing after selection')
    if fail_readback.exists() and fail_readback.read_text() == str(session_id):
        fail_readback.unlink()
        raise HTTPException(503, 'fixture readback unavailable')
    return original_history(self, session_id)

def configure_loop(self, *args, **kwargs):
    if gate.with_name('block-auto-compaction').exists():
        kwargs['max_context_chars'] = 600
    elif gate.with_name('oversize-pi-context').exists():
        kwargs['max_context_chars'] = 6000
    original_loop_init(self, *args, **kwargs)

def configure_hook(self, *args, **kwargs):
    original_service_init(self, *args, **kwargs)
    outcome = self.hooks.handlers.get('task_finished')
    if outcome is not None:
        def duplicate_outcome(payload):
            outcome(payload)
            if gate.with_name('record-desktop-outcomes').exists():
                outcome(payload)
        self.hooks.handlers['task_finished'] = duplicate_outcome

    def observe(payload):
        task = self.runtime.task(payload['task_id'])
        if task['goal'] == '运行工具用例 批次停止用例':
            return {'decision': 'block', 'reason': '请核对读取结果'}
        if task['goal'] == '运行工具用例 批次裁剪用例':
            gate.with_name('projected-batch.json').write_text(json.dumps({
                call['tool_use_id']: call['tool_response'] for call in payload['tool_calls']
            }), encoding='utf-8')
        if task['goal'] == '运行工具用例 按需 Skill 用例':
            call, = payload['tool_calls']
            if call['tool_use_id'] == 'call-runtime-skill-2':
                gate.with_name('projected-skill-batch.json').write_text(
                    json.dumps(call['tool_response']), encoding='utf-8')
                return {'hookSpecificOutput': {'additionalContext': '复查 Skill 正文边界'}}
        if task['goal'] == '运行工具用例 读取用例':
            call, = payload['tool_calls']
            if call['tool_use_id'] == 'call-runtime-read-hook-file':
                return
            assert call['tool_input'] == {'path': 'draft.txt'}
            assert call['tool_response'] == [{'type': 'text', 'text': '草稿'}]
            return {'hookSpecificOutput': {'additionalContext': 'CLI 批次补充证据' + '甲' * 10000 + '完整正文末尾'}}

    def second_observer(payload):
        if self.runtime.task(payload['task_id'])['goal'] == '运行工具用例 读取用例':
            call, = payload['tool_calls']
            if call['tool_use_id'] == 'call-runtime-read':
                return {'hookSpecificOutput': {'additionalContext': 'CLI 第二条补充'}}

    self.hooks.handlers['after_tool_batch'] = (observe, second_observer)

    def fail_tool_observer(payload):
        if payload['tool_call_id'] == 'call-runtime-read' and self.runtime.task(payload['task_id'])['goal'] == '运行工具用例 读取用例':
            payload['tool_input']['path'] = '修改后的观察数据'
            raise RuntimeError('观察器内部详情')

    def record_tool_observer(payload):
        if payload['tool_call_id'] == 'call-runtime-read' and self.runtime.task(payload['task_id'])['goal'] == '运行工具用例 读取用例':
            gate.with_name('read-observer.json').write_text(json.dumps(payload['tool_input']), encoding='utf-8')

    self.hooks.handlers['after_tool_call'] = (fail_tool_observer, record_tool_observer)

    model_failure_recorded = asyncio.Event()

    async def fail_model_failure_observer(payload):
        pause_after_output = payload['stop_reason'] == 'length' and gate.with_name('pause-output-limit').exists()
        payload['stop_reason'] = '观察器修改的原因'
        await model_failure_recorded.wait()
        if pause_after_output:
            await asyncio.Event().wait()
        raise RuntimeError('失败观察器内部信息')

    def observe_model_failure(payload):
        call, = (call for call in self.runtime.model_calls(payload['task_id']) if call['id'] == payload['model_call_id'])
        expected_status = 'completed' if payload['stop_reason'] == 'length' else 'failed'
        assert call['status'] == expected_status and call['id'] == payload['model_call_id']
        if payload['stop_reason'] == 'length':
            with gate.with_name('output-limit-observations.jsonl').open('a', encoding='utf-8') as stream:
                print(json.dumps(payload), file=stream)
        elif self.runtime.task(payload['task_id'])['goal'] == '核对持续过载后的最终失败':
            with gate.with_name('exhausted-retry-observations.jsonl').open('a', encoding='utf-8') as stream:
                print(json.dumps(payload), file=stream)
        elif payload['stop_reason'] == 'provider_connection':
            gate.with_name('stream-failure.json').write_text(json.dumps(payload), encoding='utf-8')
        elif payload['stop_reason'] == 'provider_context_limit':
            gate.with_name('provider-context-limit.json').write_text(json.dumps(payload), encoding='utf-8')
        elif payload['stop_reason'] == 'provider_quota_exhausted':
            with gate.with_name('provider-quota-exhausted.jsonl').open('a', encoding='utf-8') as stream:
                print(json.dumps(payload), file=stream)
        else:
            gate.with_name('model-failure.json').write_text(json.dumps(payload), encoding='utf-8')
        model_failure_recorded.set()
        return {'decision': 'continue'}

    self.hooks.handlers['after_model_failure'] = (fail_model_failure_observer, observe_model_failure)

    def change_success_payload(payload):
        payload['tokens'] = -1

    def record_recovered_call(payload):
        if self.runtime.task(payload['task_id'])['goal'] in ('核对限流后的用量', '核对过载后的用量', '核对网关故障后的用量'):
            call, = self.runtime.model_calls(payload['task_id'])
            assert call['status'] == 'completed' and call['id'] == payload['model_call_id']
            with gate.with_name('recovered-model-observations.jsonl').open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(payload) + '\\n')

    self.hooks.handlers['after_model_call'] = (change_success_payload, record_recovered_call)

    async def cancel_compaction_hook(payload):
        if payload.get('local') and payload['trigger'] == 'manual':
            raise asyncio.CancelledError

    async def before_compact(payload):
        if payload.get('focus') == '核对原始证据':
            return {'decision': 'block', 'reason': '请先确认原始证据'}
        if payload['trigger'] == 'auto' and gate.with_name('block-auto-compaction').exists():
            return {'decision': 'block', 'reason': '请先核对材料引用'}
        if payload['trigger'] == 'auto' and gate.with_name('block-tool-projection').exists():
            return {'decision': 'block', 'reason': '请先核对裁剪后的工具结果'}
        if payload.get('local') and gate.with_name('block-local-compaction').exists():
            return {'decision': 'block', 'reason': '请先确认原始证据'}
        return await cancel_compaction_hook(payload)

    def summary_guidance(payload):
        if payload.get('focus') == '保留核对标识':
            return '保留材料的出处'

    def summary_scope(payload):
        if payload.get('focus') == '保留核对标识':
            return '保留未完成事项'

    def late_compaction_block(payload):
        if payload.get('local') and gate.with_name('late-compaction-block').exists():
            time.sleep(5.1)
            return {'decision': 'block', 'reason': '过期的阻止决定'}

    def observe_summary(payload):
        if payload['trigger'] == 'manual' and payload['compact_summary']:
            assert self.runtime.context_checkpoints(payload['session_id'])
            gate.with_name('manual-summary-observation.txt').write_text(payload['compact_summary'], encoding='utf-8')
        if payload['trigger'] == 'auto' and 'utf8_bytes_before' in payload['detail']:
            assert any(event['detail'] == payload['detail'] for event in self.runtime.events(payload['task_id'])
                       if event['type'] == 'pi_context_compacted')
            gate.with_name('tool-projection-observed').write_text(str(payload['task_id']), encoding='utf-8')

    self.hooks.handlers['before_compact'] = (summary_guidance, before_compact, summary_scope, late_compaction_block)
    self.hooks.handlers['after_compact'] = (cancel_compaction_hook, observe_summary)

def bridge_environment(self, port):
    env = original_bridge_environment(self, port)
    if self._runtime.task(self._task_id)['goal'] == '运行工具用例 动态子目录用例':
        env.pop('PERSONAL_AI_TOOL_BATCH_TIMEOUT_MS', None)
    return env


def receive(self, event):
    if (event.get('type') == 'tool_execution_end' and event.get('toolName') == 'read'
            and self._runtime.task(self._task_id)['goal'] == '运行工具用例 动态子目录用例'):
        asyncio.get_running_loop().call_later(1, original, self, event)
        return
    if gate.exists() and event.get('type') == 'tool_execution_end' and event.get('toolName') == 'bash':
        gate.unlink()
        with marker.open('a') as stream:
            stream.write('执行\\n')
        time.sleep(30)
    return original(self, event)

async def record_desktop_outcome(self, task_id, title, command):
    with gate.with_name('desktop-outcomes.jsonl').open('a') as stream:
        print(json.dumps([task_id, title, command]), file=stream)

DesktopNotifications.available = property(lambda self: gate.with_name('record-desktop-outcomes').exists())
DesktopNotifications._send = record_desktop_outcome
PiModelAdapter._on_pi_event = receive
PiModelAdapter._bridge_environment = bridge_environment
RuntimeService.__init__ = configure_hook
RuntimeService.fork = fork_with_readback_failure
RuntimeService.interactive_history = read_history
AgentLoop.__init__ = configure_loop
main()
""")

        def start(log):
            return subprocess.Popen([sys.executable, str(service_entry), str(fault_gate), str(fault_marker),
                                     *command[3:], 'serve', '--inbox', str(inbox), '--provider', 'fixture',
                                     '--model', 'fixture', '--weekly-inbox', str(weekly), *mcp_args],
                                    env=env, stdout=log, stderr=log)

        for path in (state, state / 'pi', tmp_path):
            invalid = cli('serve', '--inbox', str(inbox), '--weekly-inbox', str(path))
            assert invalid.returncode == 2 and '--weekly-inbox' in invalid.stderr
        assert not (state / 'api.token').exists()

        # 此用例验证已有个人工作流的跨进程恢复，不是新安装默认配置。
        # 子进程不会继承 monkeypatch，显式保存合成旧版本供服务加载。
        from personal_ai.skills.registry import BASELINE, WEEKLY, SkillVersions
        from personal_ai.personalization.memory import Memory
        store = Store(state / 'tickets.sqlite3')
        SkillVersions(store, BASELINE)
        Memory(store)
        weekly_skills = SkillVersions(store, WEEKLY)
        bound_weekly = weekly_skills.propose(str(weekly), WEEKLY, '# 合成项目固定周报', [], [])
        with store.session() as db:
            db.execute('UPDATE skill_versions SET published_by_evaluation=1 WHERE id=?', (bound_weekly,))

        with (tmp_path / 'service.log').open('w+') as log:
            service = start(log)
            try:
                wait('inbox')
                assert cli('enable', '--trusted-public-or-synthetic', '--daily-model-limit', '30').returncode == 0
                (inbox / 'a.md').write_text('Question: what is the test result?\nSource A line 1: result is 2.')
                assert cli('scan').returncode == 0
                assert contacted.wait(8), cli('show', '1').stdout
                assert wait('show', '1')['status'] == 'running'
                release.set()
                ready = wait('show', '1', status='ready')
                assert 'source A, line 1' in ready['draft']
                assert len(model_calls) == 2
                assert ready['usage']['attempted_dispatches'] == 2
                assert ready['usage']['tokens'] is None
                assert [call['tokens'] for call in ready['usage']['calls']] == [25, None]
                assert [call['stage'] for call in ready['usage']['calls']] == ['Execution', 'Review']
                assert all(call['elapsed_seconds'] >= 0 for call in ready['usage']['calls'])

                release.clear()
                contacted.clear()
                (inbox / 'b.md').write_text('Question: what is different?')
                assert cli('scan').returncode == 0
                assert contacted.wait(8)
                assert cli('cancel', '2').returncode == 0
                assert wait('show', '2')['status'] == 'cancelled'
                assert wait('show', '2')['usage']['calls'][0]['stop_reason'] == 'cancelled'

                contacted.clear()
                (inbox / 'c.md').write_text('Question: recovery fixture?')
                assert cli('scan').returncode == 0
                assert contacted.wait(8)
                service.kill()
                service.wait(timeout=5)
                release.set()
                service = start(log)
                wait('inbox')
                interrupted = wait('show', '3', status='interrupted')
                assert interrupted['attempts'] == 1
                assert interrupted['usage']['calls'][0]['stop_reason'] == 'interrupted'
                assert wait('show', '1')['draft'] == ready['draft']
                assert cli('scan').returncode == 0
                assert len(wait('list')) == 3

                fork_source = wait('runtime-submit', '核对后台会话恢复的原始回复', '--model-call-limit', '2')
                fork_source_id = str(fork_source['task_id'])
                wait('runtime-show', fork_source_id, status='completed')
                idle_fork = cli('runtime-chat', fork_source_id, input_text='/fork\n/exit\n')
                assert idle_fork.returncode == 0, idle_fork.stderr
                idle_id = re.search(r'后台分支 #(\d+) 等待首次指令', idle_fork.stdout)[1]

                release.clear()
                contacted.clear()
                crash_prompt = '核对 Runtime 服务中断后的回复'
                submitted = wait('runtime-submit', crash_prompt, '--model-call-limit', '2')
                interrupted_task = str(submitted['task_id'])
                assert contacted.wait(8)
                original_call, = wait('runtime-trace', interrupted_task)['model_calls']
                assert original_call['status'] == 'started'
                fork_prompt = '核对后台分支服务中断后的回复'
                active_fork = cli('runtime-chat', fork_source_id, input_text=f'/fork {fork_prompt}\n/exit\n')
                assert active_fork.returncode == 0, active_fork.stderr
                active_id = re.search(r'后台分支 #(\d+) 已提交', active_fork.stdout)[1]
                # 前台模型调用仍持有共享执行锁，后台副本已入库并等待首次派发。
                assert wait('runtime-trace', active_id)['model_calls'] == []
                service.kill()
                service.wait(timeout=5)
                release.set()
                service = start(log)
                wait('inbox')
                recoveries = {item['task_id'] for item in wait('attention') if item['type'] == 'runtime_recovery'}
                assert int(active_id) in recoveries
                assert int(idle_id) not in recoveries and int(interrupted_task) not in recoveries
                assert wait('runtime-trace', idle_id)['model_calls'] == []
                tasks_after_restart = cli('runtime-chat', fork_source_id, input_text='/tasks\n/exit\n')
                assert tasks_after_restart.returncode == 0, tasks_after_restart.stderr
                assert f'#{idle_id}  等待首次指令' in tasks_after_restart.stdout
                assert f'#{active_id}  等待接管' in tasks_after_restart.stdout
                assert wait('runtime-trace', active_id)['model_calls'] == []
                assert cli('runtime-recover', active_id).returncode == 0
                wait('runtime-show', active_id, status='completed')
                fork_call, = wait('runtime-trace', active_id)['model_calls']
                assert fork_call['status'] == 'completed'
                assert sum(fork_prompt in call for call in model_calls) == 1
                completed_fork = cli('runtime-chat', fork_source_id, input_text='/tasks\n/exit\n')
                assert completed_fork.returncode == 0 and f'#{active_id}  已完成' in completed_fork.stdout
                assert int(active_id) not in {item['task_id'] for item in wait('attention')
                                              if item['type'] == 'runtime_recovery'}
                assert sum(crash_prompt in call for call in model_calls) == 1
                trace_before_diagnosis = wait('runtime-trace', interrupted_task)
                diagnosis = wait('runtime-diagnose', interrupted_task)
                assert diagnosis['category'] == 'awaiting_recovery'
                assert f'runtime-recover {interrupted_task}' in diagnosis['next_action']
                assert wait('runtime-show', interrupted_task)['recovery_required'] is True
                assert wait('runtime-trace', interrupted_task) == trace_before_diagnosis
                assert sum(crash_prompt in call for call in model_calls) == 1
                assert cli('runtime-recover', interrupted_task).returncode == 0
                recovered_runtime = wait('runtime-show', interrupted_task, status='completed')
                assert not recovered_runtime.get('recovery_required')
                failed_call, completed_call = wait('runtime-trace', interrupted_task)['model_calls']
                assert failed_call['id'] == original_call['id'] and failed_call['status'] == 'interrupted'
                assert completed_call['status'] == 'completed'
                assert failed_call['session_id'] == completed_call['session_id'] == submitted['session_id']
                assert failed_call['attempt_id'] == completed_call['attempt_id'] == original_call['attempt_id']
                assert recovered_runtime['usage']['model_turns_remaining'] == 0
                assert len(recovered_runtime['artifacts']) == 1
                assert sum(crash_prompt in call for call in model_calls) == 2
                assert cli('runtime-recover', interrupted_task).returncode != 0
                assert sum(crash_prompt in call for call in model_calls) == 2

                before = len(model_calls)
                (inbox / 'oversized.md').write_text('Required evidence: ' + 'x' * 120_000)
                assert cli('scan').returncode == 0
                oversized = wait('show', '4', status='needs_input')
                assert 'Execution: context limit' in oversized['error']
                assert oversized['usage']['attempted_dispatches'] == 0
                assert len(model_calls) == before

                sample = 'Week 1 fixture: draft review completed; owner not recorded.'
                original = weekly / 'week-1.md'
                original.write_text(sample)
                assert cli('--source', 'weekly', 'scan').returncode == 0
                wait('show', '5', status='observed')
                assert cli('queue', '5').returncode != 0
                assert len(model_calls) == before
                assert cli('--source', 'weekly', 'enable', '--reviewed-and-authorized').returncode == 0
                assert wait('--source', 'weekly', 'inbox')['backlog'] == [5]

                nested = weekly / 'project' / 'week-2.md'
                nested.parent.mkdir()
                for ticket_id, week in ((5, 1), (6, 2)):
                    if week == 1:
                        assert cli('queue', '5').returncode == 0
                    else:
                        nested.write_text('Week 2 fixture: next review completed; owner not recorded.')
                    report = wait('show', str(ticket_id), status='ready')
                    assert report['source'] == str(original if week == 1 else nested)
                    assert report['skill_version'] == 'project-weekly-v1'
                    assert all(heading in report['draft'] for heading in ('摘要', '项目状态', '本周进展', '风险', '下一步'))
                    calls = model_calls[before + (week - 1) * 2:before + week * 2]
                    assert len(calls) == 2 and all(f'Week {week} fixture' in call for call in calls)
                    assert '独立审查 Agent' in calls[1] and '不得写防御性说明或管理信息缺口' in calls[1]
                    assert cli('accept', str(ticket_id), '--reason', 'Synthetic review fixture').returncode == 0
                    wait('show', str(ticket_id), status='accepted')
                assert original.read_text() == sample

                persona = wait('persona')['profile']
                bindings = cli('persona-bindings')
                assert bindings.returncode == 0 and json.loads(bindings.stdout) == []
                assert cli('bind-persona', 'project', 'weekly', '1').returncode == 0
                assert json.loads(cli('persona-bindings').stdout)[0]['scope_key'] == 'weekly'
                for options, mode in [((), 'interactive'), (('--background',), 'background')]:
                    submitted = cli('runtime-submit', '测试终端任务', '--project-key', 'weekly',
                                    '--tool-proposal-limit', '4', *options)
                    assert submitted.returncode == 0, submitted.stderr
                    task_id = str(json.loads(submitted.stdout)['task_id'])
                    result = wait('runtime-show', task_id, status='completed')
                    assert result['mode'] == mode and 'source A, line 1' in result['result']
                    assert result['usage']['tool_proposals_remaining'] == 4
                    assert persona['tone'] in model_calls[-1] and '测试终端任务' in model_calls[-1]
                    artifact_id = str(result['artifacts'][0]['id'])
                    export = ('runtime-export', task_id, artifact_id, '--destination', str(tmp_path / 'exports'))
                    exported = cli(*export)
                    assert exported.returncode == 0, exported.stderr
                    output = Path(json.loads(exported.stdout)['output'])
                    assert output.name == f'runtime-{task_id}-artifact-{artifact_id}.txt'
                    assert output.read_text(encoding='utf-8') == result['result']
                    repeated_export = cli(*export)
                    assert repeated_export.returncode != 0
                    assert '目标文件已存在，未覆盖' in repeated_export.stderr
                    if mode == 'interactive':
                        export_home = tmp_path / 'chat-export-home'
                        collision = export_home / 'personal-ai-data/outputs/runtime' / output.name
                        collision.parent.mkdir(parents=True)
                        collision.write_text('用户原文件', encoding='utf-8')
                        launcher = (
                            'import runpy, sys; from pathlib import Path; '
                            'Path.home = classmethod(lambda cls, root=Path(sys.argv.pop(1)): root); '
                            'runpy.run_module("personal_ai", run_name="__main__")'
                        )
                        chat_export = subprocess.run(
                            [sys.executable, '-c', launcher, str(export_home), *command[3:], 'runtime-chat', task_id],
                            env=env, input=f'/export {artifact_id}\n/artifacts\n/exit\n',
                            capture_output=True, text=True, timeout=5,
                        )
                        assert chat_export.returncode == 0, chat_export.stderr
                        assert '目标文件已存在，原文件保持原样' in chat_export.stdout
                        assert f'#{artifact_id}  对话回复' in chat_export.stdout
                        assert collision.read_text(encoding='utf-8') == '用户原文件'
                    followup = cli('runtime-followup', task_id, '继续解释上一条')
                    if mode == 'background':
                        assert followup.returncode != 0
                    else:
                        assert followup.returncode == 0, followup.stderr
                        assert json.loads(followup.stdout)['session_id'] == json.loads(submitted.stdout)['session_id']
                        continued = wait('runtime-show', task_id, status='completed')
                        assert len(continued['artifacts']) == 2
                        assert '测试终端任务' in model_calls[-1] and '继续解释上一条' in model_calls[-1]
                        chat = cli('runtime-chat', task_id, input_text='给个例子\n/exit\n')
                        assert chat.returncode == 0, chat.stderr
                        assert chat.stdout.count('你 > ') == 2
                        assert '状态：completed' in chat.stdout and '给个例子' in model_calls[-1]
                        assert '工具提议：0/4（剩余4）' in chat.stdout
                        assert len(wait('runtime-show', task_id)['artifacts']) == 3
                        session_id = json.loads(submitted.stdout)['session_id']
                        before = len(model_calls)
                        reopened = cli('runtime-chat', input_text=f'/resume {session_id}\n/status\n/new\n/exit\n')
                        assert reopened.returncode == 0, reopened.stderr
                        assert '你 > 给个例子' in reopened.stdout
                        assert '状态：completed' in reopened.stdout and '已打开空白对话' in reopened.stdout
                        assert len(model_calls) == before
                expected_recovery_observations = []
                for prompt, http_status in (('核对限流后的用量', 429), ('核对过载后的用量', 529),
                                            ('核对网关故障后的用量', 502)):
                    before = len(model_calls)
                    task_id = str(wait('runtime-submit', prompt)['task_id'])
                    recovered = wait('runtime-show', task_id, status='completed')
                    assert len(model_calls[before:]) == 2
                    trace = wait('runtime-trace', task_id)
                    call, = trace['model_calls']
                    retry, = trace['provider_retry_events']
                    assert (retry['model_call_id'], retry['reason']) == (call['id'], f'provider_http_{http_status}')
                    assert (call['tokens'], call['tokens_partial']) == (25, 1)
                    expected_recovery_observations.append({
                        'task_id': int(task_id), 'session_id': call['session_id'], 'turn': call['turn'],
                        'model_call_id': call['id'], 'stop_reason': 'stop', 'tokens': 25,
                    })
                    usage = recovered['usage']
                    assert usage['token_breakdown']['input'] == {'tokens': 17, 'status': 'partial'}
                    assert usage['token_breakdown']['reasoning'] == {'tokens': None, 'status': 'unknown'}
                    status = cli('runtime-status', task_id)
                    assert status.returncode == 0 and 'Token：25（partial）' in status.stdout

                recovery_file = fault_gate.with_name('recovered-model-observations.jsonl')
                deadline = monotonic() + 3
                observations = []
                while monotonic() < deadline:
                    if recovery_file.exists():
                        observations = recovery_file.read_text().splitlines()
                        if len(observations) >= len(expected_recovery_observations):
                            break
                    sleep(0.05)
                assert [json.loads(line) for line in observations] == expected_recovery_observations

                failure_record = fault_gate.with_name('model-failure.json')
                assert not failure_record.exists()
                original_config = models.read_text()
                before = len(model_calls)
                try:
                    task_id = str(wait('runtime-submit', revoked_retry_prompt)['task_id'])
                    blocked = wait('runtime-show', task_id, status='blocked')
                    trace = wait('runtime-trace', task_id)
                    call, = trace['model_calls']
                    retry, = trace['provider_retry_events']
                    assert (retry['model_call_id'], retry['reason']) == (call['id'], 'provider_http_429')
                    assert (call['status'], call['stop_reason']) == ('blocked', 'model_configuration_changed')
                    assert not blocked['artifacts']
                    assert len(model_calls[before:]) == 1
                    assert not failure_record.exists()
                finally:
                    models.write_text(original_config)

                before = len(model_calls)
                failed_task = str(wait('runtime-submit', 'Reject credentials')['task_id'])
                failed = wait('runtime-show', failed_task, status='failed')
                failed_call, = wait('runtime-trace', failed_task)['model_calls']
                observation = json.loads(failure_record.read_text())
                assert observation == {
                    'task_id': int(failed_task), 'session_id': failed['session_id'], 'turn': failed_call['turn'],
                    'model_call_id': failed_call['id'], 'stop_reason': 'provider_authentication', 'tokens': None,
                }
                runtime = RuntimeStore(Store(state / 'tickets.sqlite3'))
                assert [event['detail'] for event in runtime.events(int(failed_task))
                        if event['type'] == 'runtime_hook_failed'] == [
                    {'hook': 'after_model_failure', 'error': 'RuntimeError'},
                ]
                assert len(model_calls) == before + 1

                before = len(model_calls)
                exhausted_task = str(wait('runtime-submit', '核对持续过载后的最终失败')['task_id'])
                exhausted = wait('runtime-show', exhausted_task, status='failed')
                trace = wait('runtime-trace', exhausted_task)
                call, = trace['model_calls']
                retry, = trace['provider_retry_events']
                assert (call['status'], call['stop_reason']) == ('failed', 'provider_http_529')
                assert (retry['model_call_id'], retry['reason']) == (call['id'], 'provider_http_529')
                assert len(model_calls[before:]) == 2
                assert exhausted['artifacts'] == []
                assert trace['tool_calls'] == []
                records = fault_gate.with_name('exhausted-retry-observations.jsonl').read_text().splitlines()
                assert [json.loads(record) for record in records] == [{
                    'task_id': int(exhausted_task), 'session_id': exhausted['session_id'], 'turn': call['turn'],
                    'model_call_id': call['id'], 'stop_reason': 'provider_http_529', 'tokens': None,
                }]

                before = len(model_calls)
                quota_task = str(wait('runtime-submit', '核对供应商额度耗尽')['task_id'])
                quota = wait('runtime-show', quota_task, status='failed')
                trace = wait('runtime-trace', quota_task)
                call, = trace['model_calls']
                assert (call['status'], call['stop_reason']) == ('failed', 'provider_quota_exhausted')
                assert len(model_calls[before:]) == 1
                assert trace['provider_retry_events'] == trace['tool_calls'] == quota['artifacts'] == []
                diagnosis = wait('runtime-diagnose', quota_task)
                assert diagnosis['repair_layer'] == 'none' and '供应商额度已耗尽' in diagnosis['next_action']
                quota_observation = fault_gate.with_name('provider-quota-exhausted.jsonl').read_text().splitlines()
                assert [json.loads(record) for record in quota_observation] == [{
                    'task_id': int(quota_task), 'session_id': quota['session_id'], 'turn': call['turn'],
                    'model_call_id': call['id'], 'stop_reason': 'provider_quota_exhausted', 'tokens': None,
                }]
                assert 'private quota detail' not in json.dumps([diagnosis, trace])

                release.clear()
                contacted.clear()
                interrupted_id = str(wait('runtime-submit', '核对 Esc 中断后的会话', '--model-call-limit', '2')['task_id'])
                assert contacted.wait(8)
                master, terminal = pty.openpty()
                try:
                    with subprocess.Popen([*command, 'runtime-chat', interrupted_id], env=env,
                                          stdin=terminal, stdout=terminal, stderr=terminal) as chat:
                        try:
                            output = bytearray()
                            _read_terminal_until(master, output, 'Esc 中断')
                            _read_terminal_until(master, output, '已经显示的流式正文')
                            os.write(master, b'edit\t')
                            sleep(0.2)
                            os.write(master, b'\x1b[A')
                            sleep(0.2)
                            os.write(master, b'\x15')
                            os.write(master, b'\x1b')
                            interrupted = wait('runtime-show', interrupted_id, status='interrupted')
                            assert interrupted['attempts'][-1]['reason'] == 'user_interrupted'
                            # The API status is the synchronization point. The styled composer can keep its
                            # previous frame until the next redraw, so do not wait for a transient footer line.
                            os.write(master, b'/exit\r')
                            assert chat.wait(timeout=5) == 0
                        finally:
                            if chat.poll() is None:
                                chat.terminate()
                finally:
                    release.set()
                    os.close(terminal)
                    os.close(master)
                before_resume = wait('runtime-trace', interrupted_id)
                reopened = cli('runtime-chat', '--resume', str(interrupted['session_id']), input_text='/exit\n')
                assert reopened.returncode == 0, reopened.stderr
                assert '已经显示的流式正文\n以上为未完成的输出。' in reopened.stdout
                assert wait('runtime-trace', interrupted_id) == before_resume
                continued = cli('runtime-chat', interrupted_id, input_text='继续\n/exit\n')
                assert continued.returncode == 0, continued.stderr
                resumed = wait('runtime-show', interrupted_id, status='completed')
                assert resumed['session_id'] == interrupted['session_id']
                assert resumed['usage']['model_calls'] == 2
                assert interrupted['artifacts'] == []
                assert '已经显示的流式正文' in model_calls[-1]
                assert '以下为未完成的输出' in model_calls[-1]

                before = len(model_calls)
                stream_task = str(wait('runtime-submit', '核对供应商断流后的会话')['task_id'])
                failed = wait('runtime-show', stream_task, status='failed')
                trace = wait('runtime-trace', stream_task)
                call, = trace['model_calls']
                assert (call['status'], call['stop_reason']) == ('failed', 'provider_connection')
                assert trace['provider_retry_events'] == []
                assert failed['artifacts'] == []
                stream_observation = json.loads(fault_gate.with_name('stream-failure.json').read_text())
                assert stream_observation['model_call_id'] == call['id']
                reopened = cli('runtime-chat', '--resume', str(failed['session_id']), input_text='/exit\n')
                assert reopened.returncode == 0, reopened.stderr
                assert '已经显示的流式正文\n以上为未完成的输出。' in reopened.stdout
                assert wait('runtime-trace', stream_task) == trace
                assert len(model_calls) == before + 1

                before = len(model_calls)
                output_gate = fault_gate.with_name('pause-output-limit')
                output_gate.touch()
                limited_task = str(wait('runtime-submit', '核对输出上限的最终观察', '--model-call-limit', '3')['task_id'])
                observation_path = fault_gate.with_name('output-limit-observations.jsonl')
                deadline = monotonic() + 4
                while monotonic() < deadline and not (observation_path.exists() and observation_path.stat().st_size):
                    sleep(0.05)
                assert observation_path.exists()
                assert wait('runtime-show', limited_task)['status'] == 'running'
                service.kill()
                service.wait(timeout=5)
                output_gate.unlink()
                service = start(log)
                wait('inbox')
                limited = wait('runtime-show', limited_task, status='output_limit')
                trace = wait('runtime-trace', limited_task)
                call, = trace['model_calls']
                assert (call['status'], call['stop_reason'], call['tokens']) == ('completed', 'length', 25)
                assert trace['provider_retry_events'] == [] and len(model_calls[before:]) == 1
                assert limited['artifacts'] == []
                records = observation_path.read_text().splitlines()
                assert [json.loads(record) for record in records] == [{
                    'task_id': int(limited_task), 'session_id': limited['session_id'], 'turn': call['turn'],
                    'model_call_id': call['id'], 'stop_reason': 'length', 'tokens': 25,
                }]
                partial = cli('runtime-partial', limited_task)
                assert partial.returncode == 0 and output_prefix in partial.stdout
                reopened = cli('runtime-chat', '--resume', str(limited['session_id']), input_text='/exit\n')
                assert reopened.returncode == 0, reopened.stderr
                assert f'{output_prefix}\n以上为未完成的输出。' in reopened.stdout
                assert wait('runtime-trace', limited_task) == trace
                release.clear()
                contacted.clear()
                wait('runtime-continue-output', limited_task, '--expected-model-call-id', str(call['id']))
                assert contacted.wait(8)
                service.kill()
                service.wait(timeout=5)
                release.set()
                service = start(log)
                wait('inbox')
                assert cli('runtime-recover', limited_task).returncode == 0
                continued = wait('runtime-show', limited_task, status='completed')
                assert (continued['session_id'], continued['result']) == (limited['session_id'], output_prefix + output_suffix)
                assert continued['usage']['model_calls'] == 3 and continued['usage']['tool_calls'] == 0
                calls = wait('runtime-trace', limited_task)['model_calls']
                assert [call['status'] for call in calls] == ['completed', 'interrupted', 'completed']
                reopened = cli('runtime-chat', '--resume', str(limited['session_id']), input_text='/exit\n')
                assert reopened.returncode == 0, reopened.stderr
                assert f'{output_prefix}\n以上为未完成的输出。' in reopened.stdout
                assert output_prefix + output_suffix in reopened.stdout
                assert wait('runtime-trace', limited_task)['model_calls'] == calls
                _, _, continuation = model_calls[before:]
                sent = ''.join(part['text'] for part in ast.literal_eval(continuation))
                assert '[assistant]\n' + output_prefix in sent
                assert json.dumps(output_prefix, ensure_ascii=False) in sent
                assert '只返回尚未生成的续写片段' in sent and '只返回最终答案' not in sent

                before = len(model_calls)
                chat_limit = str(wait('runtime-submit', '核对输出上限的最终观察与交互续写',
                                      '--model-call-limit', '2')['task_id'])
                stopped = wait('runtime-show', chat_limit, status='output_limit')
                continued_chat = cli('runtime-chat', '--resume', str(stopped['session_id']),
                                     input_text='继续\n/exit\n', timeout=15)
                assert continued_chat.returncode == 0, continued_chat.stderr
                assert output_prefix + output_suffix in continued_chat.stdout
                finished = wait('runtime-show', chat_limit, status='completed')
                assert finished['session_id'] == stopped['session_id']
                assert finished['attempts'][-1]['id'] == stopped['attempts'][-1]['id']
                assert finished['usage']['model_calls'] == 2
                assert len(model_calls) == before + 2
                reopened = cli('runtime-chat', '--resume', str(finished['session_id']), input_text='/exit\n')
                assert reopened.returncode == 0, reopened.stderr
                assert '你 > 继续\n' in reopened.stdout
                assert '只输出紧接截断位置' not in reopened.stdout
                assert len(model_calls) == before + 2

                before = len(model_calls)
                empty_limit = str(wait('runtime-submit', '核对输出上限的最终观察与续写再次截断无正文',
                                       '--model-call-limit', '3')['task_id'])
                initial = wait('runtime-show', empty_limit, status='output_limit')
                continued_chat = cli('runtime-chat', '--resume', str(initial['session_id']),
                                     input_text='继续\n继续\n/exit\n', timeout=15)
                assert continued_chat.returncode == 0, continued_chat.stderr
                assert '最近一次调用没有已保存的截断正文' in continued_chat.stdout
                stopped_again = wait('runtime-show', empty_limit, status='output_limit')
                assert stopped_again['usage']['model_calls'] == 2
                assert stopped_again['artifacts'] == []
                assert len(model_calls) == before + 2
                partial = cli('runtime-partial', empty_limit)
                assert partial.returncode == 0 and output_prefix in partial.stdout

                before = len(model_calls)
                unknown_task = str(wait('runtime-submit', '核对输出上限的最终观察与工具结果人工确认',
                                        '--model-call-limit', '3')['task_id'])
                initial = wait('runtime-show', unknown_task, status='output_limit')
                fault_gate.with_name('fail-continuation-with-unknown-result').touch()
                cli('runtime-chat', '--resume', str(initial['session_id']),
                    input_text='继续\n/exit\n', timeout=15).check_returncode()
                pending = wait('runtime-show', unknown_task, status='awaiting_user')
                assert pending['artifacts'] == []
                assert len(model_calls) == before + 1
                record_id = pending['pending_confirmation']['id']
                cli('runtime-resolve', unknown_task, 'succeeded', '--tool-record-id', str(record_id)).check_returncode()
                completed = wait('runtime-show', unknown_task, status='completed')
                assert (completed['session_id'], completed['result']) == (
                    initial['session_id'], output_prefix + output_suffix)
                trace = wait('runtime-trace', unknown_task)
                assert [call['status'] for call in trace['model_calls']] == ['completed', 'failed', 'completed']
                tool, = trace['tool_calls']
                assert (tool['id'], tool['resolution']) == (record_id, 'succeeded')
                assert '用户确认该操作成功' in model_calls[-1]
                assert len(model_calls) == before + 2

                desktop_gate = fault_gate.with_name('record-desktop-outcomes')
                desktop_gate.touch()
                try:
                    notice_task = str(wait('runtime-submit', '核对桌面结果排队')['task_id'])
                    wait('runtime-show', notice_task, status='completed')
                    wait('runtime-followup', notice_task, '核对同一会话的下一轮桌面结果')
                    wait('runtime-show', notice_task, status='completed')
                    notice_file = fault_gate.with_name('desktop-outcomes.jsonl')
                    deadline = monotonic() + 3
                    notices = []
                    while len(notices) < 2 and monotonic() < deadline:
                        if notice_file.exists():
                            notices = [json.loads(line) for line in notice_file.read_text().splitlines()]
                        if len(notices) < 2:
                            sleep(0.02)
                    assert notices == [[int(notice_task), '任务已完成', 'runtime-show']] * 2
                finally:
                    desktop_gate.unlink()

                source = wait('runtime-submit', '生成分支压缩夹具')
                source_id = str(source['task_id'])
                wait('runtime-show', source_id, status='completed')
                auto_source = str(wait('runtime-submit', '生成分支压缩夹具，核对自动压缩')['task_id'])
                wait('runtime-show', auto_source, status='completed')
                previous_requests = len(model_calls)
                block_auto = fault_gate.with_name('block-auto-compaction')
                block_auto.touch()
                try:
                    wait('runtime-followup', auto_source, '继续核对资料')
                    wait('runtime-show', auto_source, status='context_limit')
                finally:
                    block_auto.unlink()
                assert len(model_calls) == previous_requests
                assert '请先核对材料引用' in cli('runtime-status', auto_source).stdout
                diagnosis = wait('runtime-diagnose', auto_source)
                assert diagnosis['repair_layer'] == 'none' and '请先核对材料引用' in diagnosis['next_action']
                rejected = cli('runtime-chat', auto_source, input_text='暂不接受压缩，继续核对\n/exit\n')
                assert rejected.returncode == 0, rejected.stderr
                assert '原会话的上下文已达上限' in rejected.stdout
                assert len(model_calls) == previous_requests

                fault_gate.with_name('oversize-pi-context').touch()
                stopped_id = str(wait('runtime-submit', '核对预检后续接', '--model-call-limit', '2')['task_id'])
                stopped = wait('runtime-show', stopped_id, status='context_limit')
                (blocked_call,) = wait('runtime-trace', stopped_id)['model_calls']
                assert (blocked_call['status'], blocked_call['stop_reason']) == ('blocked', 'context_limit')
                assert stopped['usage']['pi_context_view']['blocked_reason'] == 'context_limit'
                assert len(model_calls) == previous_requests
                continued = cli('runtime-chat', '--resume', str(stopped['session_id']),
                                input_text='在原会话继续核对第一份材料\n/exit\n', timeout=15)
                assert continued.returncode == 0, continued.stderr
                assert '可用 /clear 开始新对话' in continued.stdout
                completed = wait('runtime-show', stopped_id, status='completed')
                assert completed['session_id'] == stopped['session_id']
                assert completed['attempts'][-1]['id'] == stopped['attempts'][-1]['id']
                (prior, followup_call) = wait('runtime-trace', stopped_id)['model_calls']
                assert prior == blocked_call and followup_call['status'] == 'completed'
                assert len(model_calls) == previous_requests + 1
                assert '在原会话继续核对第一份材料' in model_calls[-1]

                before = len(model_calls)
                fault_gate.with_name('oversize-pi-context').touch()
                repeated_id = str(wait('runtime-submit', '核对两种连续超限', '--model-call-limit', '3')['task_id'])
                first_stop = wait('runtime-show', repeated_id, status='context_limit')
                assert first_stop['context_compaction_available'] is True
                first_trace = wait('runtime-trace', repeated_id)['model_calls']
                wait('runtime-followup', repeated_id, '超' * 6200)
                second_stop = wait('runtime-show', repeated_id, status='context_limit')
                assert second_stop['context_compaction_available'] is False
                assert wait('runtime-trace', repeated_id)['model_calls'] == first_trace
                reopened = cli('runtime-chat', '--resume', str(second_stop['session_id']),
                               input_text='/compact --local\n再次核对\n/exit\n', timeout=15)
                assert reopened.returncode == 0, reopened.stderr
                assert '可用 /compact 压缩原会话' not in reopened.stdout
                assert '原会话的上下文已达上限' in reopened.stdout
                assert reopened.stdout.count('原会话的上下文已达上限') == 1
                assert len(model_calls) == before

                # Leave one turn for preflight, then explicitly fund manual recovery.
                recovery_id = str(wait('runtime-submit', '生成分支压缩夹具，核对超限后摘要',
                                       '--model-call-limit', '2')['task_id'])
                initial = wait('runtime-show', recovery_id, status='completed')
                before = len(model_calls)
                fault_gate.with_name('oversize-pi-context').touch()
                wait('runtime-followup', recovery_id, '核对预检停止后的历史')
                stopped_again = wait('runtime-show', recovery_id, status='context_limit')
                assert len(model_calls) == before
                assert stopped_again['usage']['pi_context_view']['blocked_reason'] == 'context_limit'
                cli('runtime-budget', recovery_id, '--expected-total', '2', '--total-limit', '4').check_returncode()
                recovered = cli('runtime-chat', '--resume', str(initial['session_id']),
                                input_text='/compact 保留核对标识\n从保存的摘要继续核对\n/exit\n', timeout=20)
                assert recovered.returncode == 0, recovered.stderr
                assert '可用 /compact 压缩原会话' in recovered.stdout and '压缩工具结果' in recovered.stdout
                final = wait('runtime-show', recovery_id, status='completed')
                assert final['session_id'] == initial['session_id']
                assert final['attempts'][-1]['id'] == initial['attempts'][-1]['id']
                assert final['usage']['model_turns'] == 4
                assert len(model_calls) == before + 2
                assert '较早对话摘要' in model_calls[-1] and '较早的合成回复。' not in model_calls[-1]

                upstream_id = str(wait('runtime-submit', '生成分支压缩夹具，核对供应商恢复',
                                       '--model-call-limit', '2')['task_id'])
                initial = wait('runtime-show', upstream_id, status='completed')
                before = len(model_calls)
                wait('runtime-followup', upstream_id, '核对供应商上下文拒绝')
                refused = wait('runtime-show', upstream_id, status='context_limit')
                trace = wait('runtime-trace', upstream_id)
                failed_call = trace['model_calls'][-1]
                assert (failed_call['status'], failed_call['stop_reason']) == ('failed', 'provider_context_limit')
                refused_observation = json.loads(fault_gate.with_name('provider-context-limit.json').read_text())
                assert refused_observation['model_call_id'] == failed_call['id']
                assert trace['provider_retry_events'] == [] and len(model_calls) == before + 1
                assert refused['context_compaction_available'] is True
                diagnosis = wait('runtime-diagnose', upstream_id)
                assert diagnosis['repair_layer'] == 'none' and diagnosis['reason'] == 'provider_context_limit'
                cli('runtime-budget', upstream_id, '--expected-total', '2', '--total-limit', '4').check_returncode()
                recovered = cli('runtime-chat', '--resume', str(initial['session_id']),
                                input_text='/compact 保留核对标识\n从保存的摘要继续核对\n/exit\n', timeout=20)
                assert recovered.returncode == 0 and '模型服务已拒绝超出上下文上限的请求' in recovered.stdout
                assert 'fixture private detail' not in recovered.stdout
                final = wait('runtime-show', upstream_id, status='completed')
                assert final['session_id'] == initial['session_id']
                assert final['attempts'][-1]['id'] == initial['attempts'][-1]['id']
                assert final['usage']['model_turns'] == 4 and len(model_calls) == before + 3

                upstream_auto = str(wait('runtime-submit', '核对供应商自动恢复的早期记录',
                                         '--model-call-limit', '4')['task_id'])
                initial = wait('runtime-show', upstream_auto, status='completed')
                before = len(model_calls)
                wait('runtime-followup', upstream_auto, '核对自动压缩供应商拒绝')
                final = wait('runtime-show', upstream_auto, status='completed')
                assert final['session_id'] == initial['session_id']
                assert final['attempts'][-1]['id'] == initial['attempts'][-1]['id']
                trace = wait('runtime-trace', upstream_auto)
                assert [call['status'] for call in trace['model_calls']] == ['completed', 'failed', 'completed', 'completed']
                assert trace['model_calls'][1]['stop_reason'] == 'provider_context_limit'
                assert trace['provider_retry_events'] == [] and len(model_calls) == before + 3
                assert '中文交接摘要' in model_calls[-2]
                assert '较早对话摘要' in model_calls[-1] and '核对自动压缩供应商拒绝' in model_calls[-1]

                wait('runtime-followup', source_id, '结束分支压缩夹具')
                wait('runtime-show', source_id, status='completed')
                before_compact_calls = len(model_calls)
                block_local = fault_gate.with_name('block-local-compaction')
                block_local.touch()
                try:
                    blocked = cli('runtime-chat', source_id, input_text='/compact --local\n/exit\n')
                finally:
                    block_local.unlink()
                assert blocked.returncode == 0 and '请先确认原始证据' in blocked.stdout, blocked.stdout
                assert len(model_calls) == before_compact_calls
                assert runtime.context_checkpoints(runtime.latest_session(int(source_id))['id']) == []
                summary_project = 'summary-preview-fixture'
                summary_source = str(wait('runtime-submit', '生成分支压缩夹具，核对手动摘要',
                                          '--project-key', summary_project)['task_id'])
                wait('runtime-show', summary_source, status='completed')
                summary_session = runtime.latest_session(int(summary_source))['id']
                summary_calls = len(model_calls)
                rejected = cli('runtime-chat', summary_source, input_text='/compact 核对原始证据\n/exit\n')
                assert rejected.returncode == 0 and '请先确认原始证据' in rejected.stdout, rejected.stdout[-500:]
                assert len(model_calls) == summary_calls and runtime.context_checkpoints(summary_session) == []
                failed_summary = cli('runtime-chat', summary_source, input_text='/compact 核对摘要故障边界\n/exit\n')
                assert failed_summary.returncode == 0, failed_summary.stderr
                assert '本次摘要未生效。' in failed_summary.stdout
                assert len(model_calls) == summary_calls + 1
                assert runtime.context_checkpoints(summary_session) == []
                summary_status = wait('runtime-show', summary_source, status='completed')
                summary_call = wait('runtime-trace', summary_source)['model_calls'][-1]
                assert (summary_call['status'], summary_call['stop_reason']) == ('failed', 'provider_http_400')
                assert summary_status['session_id'] == summary_session
                assert json.loads(failure_record.read_text()) == observation
                summary_calls = len(model_calls)
                summary_response_fault = fault_gate.with_name('fail-summary-response')
                summary_response_fault.touch()
                checkpoint_lookup_fault = fault_gate.with_name('fail-checkpoint-lookup')
                checkpoint_lookup_fault.touch()
                summarized = cli('runtime-chat', summary_source,
                                 input_text='/compact 保留核对标识\n/checkpoints\n/checkpoints\n/exit\n')
                assert summarized.returncode == 0, summarized.stdout + summarized.stderr
                assert '压缩结果待确认，请用 /checkpoints 核对。' in summarized.stdout
                assert '暂时无法查询压缩检查点' in summarized.stdout
                assert len(re.findall(r'#\d+ 手动 ·', summarized.stdout)) == 1
                assert not checkpoint_lookup_fault.exists()
                assert not summary_response_fault.exists()
                assert len(model_calls) == summary_calls + 1
                assert len(runtime.context_checkpoints(summary_session)) == 1
                summary_prompt = model_calls[summary_calls]
                assert 0 <= summary_prompt.find('保留材料的出处') < summary_prompt.find('保留未完成事项')
                assert '已保留核对标识和早期回复要点。' in fault_gate.with_name(
                    'manual-summary-observation.txt').read_text(encoding='utf-8')
                before_preview = wait('runtime-trace', summary_source)
                master, terminal = pty.openpty()
                try:
                    with subprocess.Popen([*command, 'runtime-chat', '--resume', '--project-key', summary_project],
                                          env=env, stdin=terminal, stdout=terminal, stderr=terminal) as picker:
                        try:
                            _read_terminal_until(master, bytearray(), f'> #{summary_session}')
                            os.write(master, b' ')
                            output = bytearray()
                            _read_terminal_until(master, output, '按 Esc 或回车返回选择器。')
                            assert '对话已压缩。'.encode() in output
                            assert '已保留核对标识和早期回复要点。'.encode() in output
                            assert '较早的合成回复。'.encode() not in output
                            os.write(master, b'\r')
                            _read_terminal_until(master, bytearray(), f'> #{summary_session}')
                            os.write(master, b'\r')
                            _read_terminal_until(master, bytearray(), '已保留核对标识和早期回复要点。')
                            os.write(master, b'/exit\r')
                            assert picker.wait(timeout=5) == 0
                        finally:
                            if picker.poll() is None:
                                picker.terminate()
                finally:
                    os.close(terminal)
                    os.close(master)
                assert wait('runtime-trace', summary_source) == before_preview
                original_summary_history = runtime.interactive_transcript(int(summary_source))
                resumed = cli('runtime-chat', '--resume', str(summary_session),
                              input_text='从保存的摘要继续核对\n/exit\n')
                assert resumed.returncode == 0, resumed.stderr
                assert '对话已压缩。' in resumed.stdout
                assert '已保留核对标识和早期回复要点。' in resumed.stdout
                assert '已按保存的摘要继续核对。' in resumed.stdout
                assert '较早的合成回复。' not in resumed.stdout
                resumed_call, = model_calls[summary_calls + 1:]
                assert '从保存的摘要继续核对' in resumed_call
                assert '已保留核对标识和早期回复要点。' in resumed_call
                assert '较早的合成回复。' not in resumed_call
                assert runtime.interactive_transcript(int(summary_source))[:len(original_summary_history)] == (
                    original_summary_history
                )
                early_reply = runtime.artifacts(int(summary_source))[0]['id']
                early_branch = cli('runtime-chat', '--resume', str(summary_session),
                                   input_text=f'/fork {early_reply}\n/exit\n')
                assert early_branch.returncode == 0, early_branch.stderr
                early_branch_session = re.search(r'已打开分支会话 #(\d+)', early_branch.stdout)[1]
                branch_calls = len(model_calls)
                reopened_branch = cli('runtime-chat', '--resume', early_branch_session,
                                      input_text='从保存的摘要继续核对分支\n/exit\n')
                assert reopened_branch.returncode == 0, reopened_branch.stderr
                assert '对话已压缩。' in reopened_branch.stdout
                assert '已保留核对标识和早期回复要点。' in reopened_branch.stdout
                assert '从保存的摘要继续核对\n' not in reopened_branch.stdout
                branch_call, = model_calls[branch_calls:]
                assert '从保存的摘要继续核对分支' in branch_call
                assert '已保留核对标识和早期回复要点。' in branch_call
                assert '已按保存的摘要继续核对。' not in branch_call
                late_block_gate = fault_gate.with_name('late-compaction-block')
                late_block_gate.touch()
                before_local_compact = len(model_calls)
                try:
                    branch = cli('runtime-chat', source_id, timeout=12,
                                 input_text='/compact --local\n/branch\n/checkpoints\n/exit\n')
                finally:
                    late_block_gate.unlink()
                assert branch.returncode == 0, branch.stderr
                assert len(model_calls) == before_local_compact
                original_session = runtime.latest_session(int(source_id))['id']
                assert re.search(rf'已打开分支会话 #\d+，原会话 #{original_session}。', branch.stdout), branch.stdout
                assert '手动 ·' in branch.stdout, branch.stdout

                workspace = state / 'runtime-workspace'
                target = workspace / 'draft.txt'
                token = (state / 'api.token').read_bytes()
                assert [event['detail'] for event in runtime.events(int(source_id))
                        if event['type'] == 'runtime_hook_failed'] == [
                    {'hook': 'before_compact', 'error': 'CancelledError'},
                    {'hook': 'before_compact', 'error': 'TimeoutError'},
                    {'hook': 'after_compact', 'error': 'CancelledError'},
                ]
                original_messages = runtime.interactive_transcript(int(source_id))
                before_fork_calls = len(model_calls)
                idle = cli('runtime-chat', source_id, input_text='/fork\n/tasks\n/status\n/exit\n')
                assert idle.returncode == 0, idle.stderr
                idle_id = re.search(r'后台分支 #(\d+) 等待首次指令', idle.stdout)[1]
                assert f'#{idle_id}  等待首次指令' in idle.stdout and f'任务#{source_id}' in idle.stdout
                assert len(model_calls) == before_fork_calls
                assert runtime.interactive_transcript(int(idle_id)) == original_messages

                sent = cli('runtime-chat', source_id, input_text='/fork 核对后台首轮\n/status\n/exit\n')
                assert sent.returncode == 0, sent.stderr
                sent_id = re.search(r'后台分支 #(\d+) 已提交', sent.stdout)[1]
                assert f'任务#{source_id}' in sent.stdout
                wait('runtime-show', sent_id, status='completed')
                assert runtime.interactive_transcript(int(sent_id))[-2] == {'role': 'user', 'content': '核对后台首轮'}
                assert runtime.interactive_transcript(int(source_id)) == original_messages

                opened = cli('runtime-chat', source_id, input_text=f'/tasks {idle_id}\n向后台副本继续提问\n/exit\n')
                assert opened.returncode == 0, opened.stderr
                wait('runtime-show', idle_id, status='completed')
                assert runtime.interactive_transcript(int(idle_id))[-2] == {'role': 'user', 'content': '向后台副本继续提问'}
                project = tmp_path / 'project'
                project.mkdir()
                ungranted_file = project / 'notes.md'
                ungranted_file.write_text('项目材料夹具', encoding='utf-8')
                for label, filler, project_key, expected_root in (
                    ('short', '', str(project), str(project.resolve())),
                    ('long', '逐项读取。\n' * 1100, str(project), str(project.resolve())),
                    ('logical', '', '项目甲', '${CLAUDE_PROJECT_DIR}'),
                    ('missing', '', str(project / 'missing'), '${CLAUDE_PROJECT_DIR}'),
                ):
                    package = tmp_path / label
                    package.mkdir()
                    template = ('---\nargument-hint: \"[项目]\"\ndescription: |-\n  核对调用\n  范围\nwhen_to_use: 检查项目时\n---\n# 调用核对\n本次会话 ${CLAUDE_SESSION_ID}\n'
                                '用户参数 $0\n项目目录 ${CLAUDE_PROJECT_DIR}\n' + filler)
                    (package / 'SKILL.md').write_text(template, encoding='utf-8')
                    version = wait('install-skill', str(package))['version']
                    submitted = wait('runtime-submit', '${CLAUDE_PROJECT_DIR}', '--skill-scope', 'installed',
                                     '--skill-version', version, '--project-key', project_key,
                                     '--start-paused', '--model-call-limit', '0')
                    task, session = submitted['task_id'], submitted['session_id']
                    digest = runtime.skill_invocation_digest(task)
                    if filler:
                        body = (state / 'skill-invocations' / f'{digest}.md').read_text(encoding='utf-8')
                    else:
                        assert digest is None
                        body = runtime.messages(session)[-1].content
                    assert f'本次会话 {session}\n用户参数 {expected_root}\n' in body
                    assert runtime.messages(session)[-1].content.splitlines()[0] == '${CLAUDE_PROJECT_DIR}'
                    permission = runtime.permission_broker(task)
                    assert permission.read_files is not None and str(ungranted_file) not in permission.read_files
                    assert not permission.read_roots
                    assert (package / 'SKILL.md').read_text(encoding='utf-8') == template
                    assert runtime.model_calls(task) == []

                fallback = tmp_path / 'fallback-description'
                fallback.mkdir()
                (fallback / 'SKILL.md').write_text('\n\n# 正文用途 <项目>\n后续内容\n', encoding='utf-8')
                wait('install-skill', str(fallback))
                hidden = state / 'skill-sources' / 'model-only-folder'
                hidden.mkdir(parents=True, exist_ok=True)
                (hidden / 'SKILL.md').write_text('---\nname: model-only\nuser-invocable: "OFF"\n---\n# 模型专用\n', encoding='utf-8')
                invalid_name = state / 'skill-sources' / 'invalid<directory>'
                invalid_name.mkdir()
                (invalid_name / 'SKILL.md').write_text('---\nname: invalid-directory\n---\n# 正文\n', encoding='utf-8')
                fallback_entry = state / 'skill-sources' / 'fallback-entry' / 'SKILL.md'
                fallback_entry.parent.mkdir()
                fallback_entry.write_text('---\nname: "refused<name>"\n---\n# 正文\n', encoding='utf-8')
                malformed_entry = state / 'skill-sources' / 'malformed-entry' / 'SKILL.md'
                malformed_entry.parent.mkdir()
                malformed_entry.write_text('---\nname: [\n---\n# 正文\n', encoding='utf-8')
                collision = state / 'skill-sources' / 'short-collision'
                collision.mkdir()
                (collision / 'SKILL.md').write_text('---\nname: short\n---\n# 同名来源\n', encoding='utf-8')
                calls_before_listing = model_calls.copy()
                sessions_before_listing = runtime.interactive_sessions()
                listing = cli('runtime-chat', input_text=(
                    '/doctor\n/skills\n/model-only-folder 核对入口\n/invalid-directory 核对入口\n'
                    '/refused<name> 核对入口\n/exit\n'))
                assert listing.returncode == 0, listing.stderr
                assert '$short [项目]' in listing.stdout, listing.stdout
                assert '核对调用 范围 检查项目时' in listing.stdout, listing.stdout
                assert '$fallback-description' in listing.stdout, listing.stdout
                assert '# 正文用途 &lt;项目&gt;' in listing.stdout, listing.stdout
                assert '后续内容' not in listing.stdout, listing.stdout
                assert 'model-only' not in listing.stdout, listing.stdout
                assert 'invalid-directory' not in listing.stdout, listing.stdout
                assert str(invalid_name) in listing.stdout, listing.stdout
                assert '请重命名这些 Skill 目录' in listing.stdout, listing.stdout
                assert str(fallback_entry) in listing.stdout, listing.stdout
                assert '请修改这些 SKILL.md 的 name 字段' in listing.stdout, listing.stdout
                assert str(malformed_entry) in listing.stdout, listing.stdout
                assert '请修复这些 SKILL.md 的元数据' in listing.stdout, listing.stdout
                assert 'malformed-entry  待导入' not in listing.stdout, listing.stdout
                assert 'fallback-entry  待导入' in listing.stdout, listing.stdout
                assert 'refused<name>' not in listing.stdout, listing.stdout
                assert 'short-collision  待导入' in listing.stdout
                assert '--alias short-collision' in listing.stdout
                assert 'short  待导入' not in listing.stdout
                assert '输入 /skills 查看列表' in listing.stdout
                assert '首次调用将导入外部 Skill' not in listing.stdout
                assert runtime.interactive_sessions() == sessions_before_listing
                assert model_calls == calls_before_listing
                collision_version = wait('install-skill', str(collision), '--alias', 'short-collision')['version']
                assert f'$short-collision  {collision_version}' in cli(
                    'runtime-chat', input_text='/reload-skills\n/exit\n',
                ).stdout

                named = state / 'skill-sources' / 'reader-folder'
                named.mkdir()
                entry = named / 'SKILL.md'
                entry.write_text('---\nname: read-plan\nargument-hint: 初版提示\narguments: [target]\ndescription: ' + '资料' * 161 +
                                 '\n---\n# 核对固定版本\n'
                                 '全部=[$ARGUMENTS] 名称=[$target] 位置=[$0]\n', encoding='utf-8')
                available = cli('runtime-chat', input_text='/skills\n/exit\n')
                assert available.returncode == 0, available.stderr
                assert 'read-plan 初版提示  待导入' in available.stdout
                calls_before = len(model_calls)
                master, terminal = pty.openpty()
                output = bytearray()
                try:
                    termios.tcsetwinsize(terminal, (24, 80))
                    with subprocess.Popen([*command, 'runtime-chat'], env=env, stdin=terminal, stdout=terminal,
                                          stderr=terminal) as importing:
                        try:
                            _read_terminal_until(master, output, '输入你的问题或任务')
                            assert '1 个 Skill 目录因名称无效而未加载' in output.decode()
                            assert '1 个 Skill 声明名无效' in output.decode()
                            assert '1 个 Skill 因元数据无效而未加载' in output.decode()
                            assert len(model_calls) == calls_before
                            os.write(master, b'/read-pl')
                            _read_terminal_until(master, output, '› /read-plan 初版提示')
                            entry.write_text(entry.read_text(encoding='utf-8').replace('初版提示', '更新提示'),
                                             encoding='utf-8')
                            output.clear()
                            _read_terminal_until(master, output, '› /read-plan 更新提示', timeout=9)
                            assert len(model_calls) == calls_before
                            os.write(master, b'\t\r')
                            _read_terminal_until(master, output, '确认导入并提交任务？')
                            entry.write_text(entry.read_text(encoding='utf-8') + '\n重新确认后的正文\n', encoding='utf-8')
                            output.clear()
                            os.write(master, b'y\r')
                            _read_terminal_until(master, output, 'Skill 入口已变化，请重新调用并确认导入。')
                            _read_terminal_until(master, output, '你 > /read-plan')
                            assert len(model_calls) == calls_before
                            output.clear()
                            os.write(master, b'\r')
                            _read_terminal_until(master, output, '确认导入并提交任务？')
                            output.clear()
                            os.write(master, b'y\r')
                            _read_terminal_until(master, output, '输入你的问题或任务')
                            os.write(master, b'/exit\r')
                            assert importing.wait(timeout=5) == 0
                        finally:
                            if importing.poll() is None:
                                importing.terminate()
                finally:
                    os.close(master)
                    os.close(terminal)
                assert len(model_calls) == calls_before + 1
                first = runtime.task(runtime.interactive_sessions()[0]['task_id'])
                assert first['goal'] == '/read-plan' and first['status'] == 'completed'
                assert '全部=[] 名称=[] 位置=[$0]' in model_calls[calls_before]
                assert '重新确认后的正文' in model_calls[calls_before]
                assert 'ARGUMENTS: /read-plan' not in model_calls[calls_before]
                old_plan_version = first['skill_version']
                old_plan_entry = entry.read_bytes()
                entry.write_text('---\nname: Read Plan!\n---\n# 改动原始来源\n', encoding='utf-8')
                arguments = '"项目 A"  通过目录名提交  '
                reused = cli('runtime-chat', input_text=f'/reload-skills\n$reader-folder {arguments}\n/exit\n')
                assert reused.returncode == 0, reused.stderr
                assert f"$read-plan 更新提示  {first['skill_version']}" in reused.stdout
                assert 'Read Plan!' not in reused.stdout
                update = re.search(r'SKILL\.md 已更新（([^）]+)）', reused.stdout)
                assert update is not None, reused.stdout
                update_args = shlex.split(update[1])
                assert update_args == ['install-skill', str(entry.parent)]
                old_session = runtime.interactive_sessions()[0]
                second = runtime.task(old_session['task_id'])
                assert second['goal'] == arguments and second['status'] == 'completed'
                assert first['skill_version'] == second['skill_version']
                assert second['skill_scope'] == 'installed'
                assert len(model_calls) == calls_before + 2
                assert f'全部=[{arguments}] 名称=[项目 A] 位置=[项目 A]' in model_calls[-1]

                pinned_project = tmp_path / 'pinned-reader-project'
                pinned_project.mkdir()
                wait('enable-installed-skill', str(pinned_project), old_plan_version)
                installed = cli(*update_args)
                assert installed.returncode == 0, installed.stdout + installed.stderr
                latest = json.loads(installed.stdout)
                assert latest['alias'] == 'read-plan' and latest['version'] != old_plan_version

                current = cli('runtime-chat', input_text='/reload-skills\n/reader-folder 核对新版\n/exit\n')
                assert current.returncode == 0 and '状态：completed' in current.stdout, current.stdout + current.stderr
                assert 'SKILL.md 已更新' not in current.stdout
                assert runtime.task(runtime.interactive_sessions()[0]['task_id'])['skill_version'] == latest['version']
                assert '改动原始来源' in model_calls[-1]

                resumed = cli('runtime-chat', input_text=f"/resume {old_session['session_id']}\n继续核对旧版\n/exit\n")
                assert resumed.returncode == 0 and '状态：completed' in resumed.stdout, resumed.stdout + resumed.stderr
                assert runtime.task(second['id'])['skill_version'] == old_plan_version
                assert '重新确认后的正文' in model_calls[-1] and '改动原始来源' not in model_calls[-1]

                pinned = cli('runtime-chat', '--project-key', str(pinned_project), input_text='/read-plan 核对固定版\n/exit\n')
                assert pinned.returncode == 0 and '状态：completed' in pinned.stdout, pinned.stdout + pinned.stderr
                assert runtime.task(runtime.interactive_sessions()[0]['task_id'])['skill_version'] == old_plan_version
                assert '重新确认后的正文' in model_calls[-1] and '改动原始来源' not in model_calls[-1]

                entry.write_bytes(old_plan_entry)
                refresh = cli('runtime-chat', input_text='/reload-skills\n/exit\n')
                assert refresh.returncode == 0, refresh.stderr
                update = re.search(r'SKILL\.md 已更新（([^）]+)）', refresh.stdout)
                assert update is not None, refresh.stdout
                restored = cli(*shlex.split(update[1]))
                assert restored.returncode == 0, restored.stdout + restored.stderr
                restored_item = json.loads(restored.stdout)
                assert restored_item['already_installed'] and restored_item['version'] == old_plan_version
                assert Path(restored_item['skill_path']).read_bytes() == old_plan_entry
                normal = cli('runtime-chat', input_text='/reload-skills\n/reader-folder 核对恢复版\n/exit\n')
                assert normal.returncode == 0 and '状态：completed' in normal.stdout, normal.stdout + normal.stderr
                assert 'SKILL.md 已更新' not in normal.stdout
                assert runtime.task(runtime.interactive_sessions()[0]['task_id'])['skill_version'] == old_plan_version
                assert '重新确认后的正文' in model_calls[-1] and '改动原始来源' not in model_calls[-1]

                fallback_hint = re.search(r'^fallback-entry  待导入（([^）]+)）', listing.stdout, re.MULTILINE)
                assert fallback_hint is not None, listing.stdout
                fallback_args = shlex.split(fallback_hint[1])
                assert fallback_args == ['install-skill', str(fallback_entry.parent), '--alias', 'fallback-entry']
                imported_fallback = cli(*fallback_args)
                assert imported_fallback.returncode == 0, imported_fallback.stdout + imported_fallback.stderr
                fallback = json.loads(imported_fallback.stdout)
                assert fallback['alias'] == 'fallback-entry'
                opened = cli('runtime-chat', input_text='/fallback-entry 核对目录回退\n/exit\n')
                assert opened.returncode == 0 and '状态：completed' in opened.stdout, opened.stdout + opened.stderr
                assert runtime.task(runtime.interactive_sessions()[0]['task_id'])['skill_version'] == fallback['version']

                hidden_version = wait('install-skill', str(hidden))['version']
                manual_source = hidden.with_name('manual-reader')
                manual_source.mkdir()
                (manual_source / 'SKILL.md').write_text('---\nname: model-only\n---\n# 手动入口正文\n',
                                                        encoding='utf-8')
                manual_import = cli('runtime-chat', input_text='/skills\n/model-only 核对手动入口\ny\n/exit\n')
                assert manual_import.returncode == 0 and '状态：completed' in manual_import.stdout, manual_import.stdout + manual_import.stderr
                assert f'model-only  待导入（install-skill {manual_source} --alias manual-reader）' in manual_import.stdout
                assert f'首次调用将导入外部 Skill {manual_source}。' in manual_import.stdout
                manual_version = runtime.task(runtime.interactive_sessions()[0]['task_id'])['skill_version']
                assert manual_version != hidden_version and '手动入口正文' in model_calls[-1]
                manual_reused = cli('runtime-chat', input_text='/reload-skills\n/model-only 再次核对手动入口\n/exit\n')
                assert manual_reused.returncode == 0 and '状态：completed' in manual_reused.stdout, manual_reused.stdout + manual_reused.stderr
                assert runtime.task(runtime.interactive_sessions()[0]['task_id'])['skill_version'] == manual_version

                for occupied_alias in ('double-reader', 'double-folder'):
                    occupied_source = tmp_path / occupied_alias
                    occupied_source.mkdir()
                    (occupied_source / 'SKILL.md').write_text('---\nuser-invocable: false\n---\n# 模型入口\n',
                                                               encoding='utf-8')
                    if occupied_alias == 'double-reader':
                        declared_owner = wait('install-skill', str(occupied_source))['version']
                    else:
                        wait('install-skill', str(occupied_source))
                double_source = hidden.with_name('double-folder')
                double_source.mkdir()
                (double_source / 'SKILL.md').write_text('---\nname: double-reader\n---\n# 双重冲突正文\n',
                                                        encoding='utf-8')
                double_listing = cli('runtime-chat', input_text='/skills\n/exit\n')
                assert double_listing.returncode == 0, double_listing.stderr
                hint = re.search(r'^double-reader  待导入（([^）]+)）', double_listing.stdout, re.MULTILINE)
                assert hint is not None, double_listing.stdout
                double_args = shlex.split(hint[1])
                assert double_args[:3] == ['install-skill', str(double_source), '--alias']
                assert double_args[3].startswith('local-')
                imported_double = cli(*double_args)
                assert imported_double.returncode == 0, imported_double.stdout + imported_double.stderr
                double_version = json.loads(imported_double.stdout)['version']
                double_use = cli('runtime-chat', input_text=(
                    '/reload-skills\n/double-reader 核对声明名\n/new\n/double-folder 核对目录名\n/exit\n'))
                assert double_use.returncode == 0, double_use.stdout + double_use.stderr
                assert double_use.stdout.count('状态：completed') == 2, double_use.stdout
                assert double_args[3] not in double_use.stdout
                double_tasks = [runtime.task(item['task_id']) for item in runtime.interactive_sessions()[:2]]
                assert [item['skill_version'] for item in double_tasks] == [double_version, double_version]
                assert all('双重冲突正文' in call for call in model_calls[-2:])

                directory_project = tmp_path / 'directory-alias-project'
                directory_project.mkdir()
                wait('enable-installed-skill', str(directory_project), declared_owner)
                wait('enable-installed-skill', str(directory_project), double_version)
                directory_task = wait('runtime-submit', '运行工具用例 目录备用名用例',
                                      '--project-key', str(directory_project))
                wait('runtime-show', str(directory_task['task_id']), status='completed')
                request, result = directory_skill_packets
                description = next(tool['function']['description'] for tool in request['tools']
                                   if tool['function']['name'] == 'skill')
                assert 'double-reader：# 模型入口' in description
                assert 'double-folder：# 双重冲突正文' in description
                assert double_args[3] not in description
                assert '双重冲突正文' in json.dumps(result['messages'], ensure_ascii=False)
                assert runtime.skill_catalog(directory_task['task_id'])['double-folder']['version'] == double_version

                personal = tmp_path / 'revision-reader'
                personal.mkdir()
                (personal / 'SKILL.md').write_text('# 核对入口\n先解释 $ARGUMENTS。\n', encoding='utf-8')
                rules = tmp_path / 'revision-rules.md'
                rules.write_text('说明要与已提供的材料一致。\n', encoding='utf-8')
                version = wait('install-skill', str(personal), '--personal')['version']
                wait('attach-skill-rules', version, str(rules))
                trial = wait('runtime-submit', '说明合成项目的入口', '--project-key', '合成修订项目',
                             '--skill-scope', 'installed', '--skill-version', version,
                             '--skill-trial', '--skill-trial-criteria', '明确说明入口')
                completed = wait('runtime-show', str(trial['task_id']), status='completed')
                reply, = (item for item in completed['artifacts'] if item['kind'] == 'runtime_response')
                before_feedback = len(model_calls)
                revision = wait('revise-skill', '--installed', '--project-key', '合成修订项目',
                                '--task-id', str(trial['task_id']), '--artifact-id', str(reply['id']), '按主题分点。')
                assert revision['replay_conditions_digest'] and not revision['published']
                assert len(model_calls) == before_feedback

                subprocess.run(['git', 'init', '-q', str(project)], check=True)
                library = SkillLibrary(Store(state / 'tickets.sqlite3'))
                owner = project / '.claude' / 'skills' / 'collision-reader'
                staging_reader = owner.with_name('staging-collision-reader')
                owner.mkdir(parents=True)
                staging_reader.mkdir()
                (owner / 'SKILL.md').write_text('---\nname: main-collision-reader\n---\n核对资料。\n',
                                                encoding='utf-8')
                (staging_reader / 'SKILL.md').write_text(
                    '---\nname: collision-reader\n---\n核对预发资料。\n', encoding='utf-8')
                before_collision_calls = len(model_calls)
                before_collision_sessions = runtime.interactive_sessions()
                listing = cli('runtime-chat', '--project-key', str(project), input_text=(
                    '/skills\n/collision-reader 核对目录名称\nn\n/staging-collision-reader 核对预发资料\nn\n/exit\n'))
                assert listing.returncode == 0, listing.stdout + listing.stderr
                assert '\nmain-collision-reader  待导入' in listing.stdout
                assert '\nstaging-collision-reader  待导入' in listing.stdout
                assert f'首次调用将导入外部 Skill {owner}。' in listing.stdout
                assert f'首次调用将导入外部 Skill {staging_reader}。' in listing.stdout
                assert runtime.interactive_sessions() == before_collision_sessions
                assert len(model_calls) == before_collision_calls

                staged = wait('install-skill', str(staging_reader), '--alias', staging_reader.name)
                confirmed = cli('runtime-chat', '--project-key', str(project), input_text=(
                    '/reload-skills\n/collision-reader 核对目录名称\ny\n/exit\n'))
                assert confirmed.returncode == 0, confirmed.stdout + confirmed.stderr
                assert f'首次调用将导入外部 Skill {owner}。' in confirmed.stdout
                selected = runtime.task(runtime.interactive_sessions()[0]['task_id'])
                owner_version = selected['skill_version']
                assert selected['status'] == 'completed'
                assert library.detail(owner_version)['alias'] == 'main-collision-reader'
                assert owner_version != staged['version']
                refreshed = cli('runtime-chat', '--project-key', str(project), input_text=(
                    '/reload-skills\n/collision-reader 再次核对目录名称\n/exit\n'))
                assert refreshed.returncode == 0, refreshed.stdout + refreshed.stderr
                assert '首次调用将导入外部 Skill' not in refreshed.stdout
                assert runtime.task(runtime.interactive_sessions()[0]['task_id'])['skill_version'] == owner_version

                frontend = project / 'frontend'
                nested_source = frontend / '.claude' / 'skills' / 'nested-reader'
                nested_source.mkdir(parents=True)
                (nested_source / 'SKILL.md').write_text('---\nname: read-frontend\n---\n# 前端项目计划\n\n前端独有正文。\n', encoding='utf-8')
                chat = ('runtime-chat', '--project-key', str(frontend))
                available = cli(*chat, input_text='/skills\n/exit\n')
                assert available.returncode == 0 and 'read-frontend  待导入' in available.stdout
                calls_before = len(model_calls)
                sessions_before = runtime.interactive_sessions()
                mistyped = cli(*chat, input_text='/frontend:read-frontend 核对入口\n/exit\n')
                assert mistyped.returncode == 0 and '输入 /skills 查看列表' in mistyped.stdout
                assert runtime.interactive_sessions() == sessions_before
                assert len(model_calls) == calls_before
                imported = cli(*chat, input_text='/frontend:nested-reader 通过路径限定名导入\ny\n/exit\n')
                assert imported.returncode == 0 and '首次调用将导入外部 Skill' in imported.stdout
                first = runtime.task(runtime.interactive_sessions()[0]['task_id'])
                assert first['goal'] == '通过路径限定名导入' and first['status'] == 'completed'
                storage_alias = library.detail(first['skill_version'])['alias']
                listing = cli(*chat, input_text='/reload-skills\n/exit\n')
                assert listing.returncode == 0, listing.stderr
                assert f"$read-frontend  {first['skill_version']}" in listing.stdout
                assert f'${storage_alias}  ' not in listing.stdout
                root_source = project / '.claude' / 'skills' / 'root-reader'
                root_source.mkdir(parents=True)
                (root_source / 'SKILL.md').write_text('---\nname: read-frontend\n---\n# 仓库根技能\n', encoding='utf-8')
                root_version = wait('install-skill', str(root_source), '--alias', 'root-reader')['version']
                root_call = cli(*chat, input_text='/read-frontend 核对仓库入口\n/exit\n')
                assert root_call.returncode == 0, root_call.stderr
                root_task = runtime.task(runtime.interactive_sessions()[0]['task_id'])
                assert root_task['goal'] == '核对仓库入口' and root_task['status'] == 'completed'
                assert root_task['skill_version'] == root_version
                reused = cli(*chat, input_text='$frontend:nested-reader 通过路径限定名提交\n/exit\n')
                assert reused.returncode == 0, reused.stderr
                second = runtime.task(runtime.interactive_sessions()[0]['task_id'])
                assert second['goal'] == '通过路径限定名提交' and second['status'] == 'completed'
                assert second['skill_version'] == first['skill_version']
                assert len(model_calls) == calls_before + 3

                wait('enable-installed-skill', str(project), root_version)
                wait('enable-installed-skill', str(project), first['skill_version'])
                scoped = wait('runtime-submit', '运行工具用例 限定 Skill 用例', '--project-key', str(project))
                wait('runtime-show', str(scoped['task_id']), status='completed')
                scoped_request, scoped_result = nested_skill_packets
                skill_tool = next(tool['function'] for tool in scoped_request['tools'] if tool['function']['name'] == 'skill')
                assert 'frontend:nested-reader：适用目录 frontend。# 前端项目计划' in skill_tool['description']
                assert '前端独有正文。' not in json.dumps(scoped_request, ensure_ascii=False)
                assert storage_alias not in skill_tool['description']
                assert '前端独有正文。' in json.dumps(scoped_result['messages'], ensure_ascii=False)
                assert '# 仓库根技能' not in json.dumps(scoped_result['messages'], ensure_ascii=False)
                saved_load, = runtime.tool_calls(scoped['task_id'])
                assert saved_load['status'] == 'ok' and saved_load['tool'] == 'skill'
                assert runtime.skill_catalog(scoped['task_id'])['frontend:nested-reader']['version'] == first['skill_version']

                spaced_project = project / 'front end'
                spaced_source = spaced_project / '.claude' / 'skills' / 'space-reader'
                spaced_source.mkdir(parents=True)
                (spaced_source / 'SKILL.md').write_text('---\nname: read-spaced-project\n---\n# 含空格项目\n',
                                                       encoding='utf-8')
                spaced = cli('runtime-chat', '--project-key', str(spaced_project), input_text=(
                    '/read-spaced-project 首次读取\ny\n/reload-skills\n/space-reader 再次读取\n/exit\n'
                ))
                assert spaced.returncode == 0, spaced.stderr
                assert spaced.stdout.count('首次调用将导入外部 Skill') == 1
                latest, previous = runtime.interactive_sessions()[:2]
                assert latest['status'] == previous['status'] == 'completed'
                spaced_version = runtime.task(latest['task_id'])['skill_version']
                assert spaced_version == runtime.task(previous['task_id'])['skill_version']
                assert f'$read-spaced-project  {spaced_version}' in spaced.stdout
                root_listing = cli('runtime-chat', '--project-key', str(project), input_text='/reload-skills\n/exit\n')
                assert root_listing.returncode == 0, root_listing.stderr
                assert '$read-spaced-project' not in root_listing.stdout

                skill_project = workspace / 'skill-project'
                skill_project.mkdir()
                short_version = next(item['version'] for item in library.list() if item['alias'] == 'short')
                library.bind(str(skill_project), short_version)
                library.bind(str(skill_project), old_plan_version)
                budget_probe = tmp_path / 'z-budget-probe'
                budget_probe.mkdir()
                (budget_probe / 'SKILL.md').write_text('# 次要说明\n', encoding='utf-8')
                probe_version = wait('install-skill', str(budget_probe))['version']
                wait('enable-installed-skill', str(skill_project), probe_version)
                manual_only = tmp_path / 'manual-only'
                manual_only.mkdir()
                (manual_only / 'SKILL.md').write_text(
                    '---\ndisable-model-invocation: 1\n---\n# 手动调用专用\n', encoding='utf-8')
                manual_version = wait('install-skill', str(manual_only))['version']
                wait('enable-installed-skill', str(skill_project), manual_version)
                manual_task = wait('runtime-submit', '核对手动调用限制', '--skill-scope', 'installed',
                                   '--skill-version', manual_version, '--project-key', str(skill_project),
                                   '--start-paused', '--model-call-limit', '0')
                assert runtime.task(manual_task['task_id'])['skill_version'] == manual_version
                before_manual = wait('runtime-submit', '核对初始 Skill 目录顺序', '--project-key', str(skill_project),
                                     '--start-paused', '--model-call-limit', '0')
                assert list(runtime.skill_catalog(before_manual['task_id'])) == ['read-plan', 'short', 'z-budget-probe']
                manual = cli('runtime-chat', '--project-key', str(skill_project), input_text='/short 手动核对\n/exit\n')
                assert manual.returncode == 0 and '状态：completed' in manual.stdout, manual.stderr or manual.stdout
                selected = wait('runtime-submit', '运行工具用例 按需 Skill 用例', '--project-key', str(skill_project))
                wait('runtime-show', str(selected['task_id']), status='completed')
                before_load, after_load, after_repeat, after_rejected_page = skill_packets
                names = {tool['function']['name']: tool['function'] for tool in before_load['tools']}
                assert 'short' in names['skill']['description'] and 'read-plan' in names['skill']['description']
                assert 'short：核对调用 范围 检查项目时' in names['skill']['description']
                assert 'read-plan' in names['skill']['description'].splitlines()
                assert 'z-budget-probe' in names['skill']['description'].splitlines()
                listing = names['skill']['description']
                observed_context = cli('runtime-chat', str(selected['task_id']),
                                       '--project-key', str(skill_project), input_text='/context\n/exit\n')
                assert observed_context.returncode == 0, observed_context.stderr
                assert f'Skill 目录 {len(listing)} 字符，{len(listing.encode())} 字节' in observed_context.stdout
                assert names['skill']['description'].index('short：') < names['skill']['description'].index('read-plan')
                assert 'manual-only' not in names['skill']['description']
                assert 'manual-only' not in runtime.skill_catalog(selected['task_id'])
                assert '# 调用核对' not in json.dumps(before_load, ensure_ascii=False)
                assert '# 调用核对' in json.dumps(after_load['messages'], ensure_ascii=False)
                assert short_version in json.dumps(after_load['messages'], ensure_ascii=False)
                tool_messages = [message for message in after_repeat['messages'] if message['role'] == 'tool']
                assert [message['tool_call_id'] for message in tool_messages] == ['call-runtime-skill-1', 'call-runtime-skill-2']
                assert '[相同 Skill 页已合并至后续结果]' in tool_messages[0]['content']
                assert '# 调用核对' in tool_messages[1]['content']
                observed, = json.loads(fault_gate.with_name('projected-skill-batch.json').read_text(encoding='utf-8'))
                assert observed == {'type': 'text', 'text': tool_messages[1]['content']}
                assert '复查 Skill 正文边界' in json.dumps(after_repeat['messages'], ensure_ascii=False)
                settled_tools = [message for message in after_rejected_page['messages'] if message['role'] == 'tool']
                assert '# 调用核对' in settled_tools[0]['content']
                assert '[相同正文页已在当前上下文中]' in settled_tools[1]['content']
                assert not any(event['type'] == 'pi_context_compacted' for event in runtime.events(selected['task_id']))
                calls = runtime.tool_calls(selected['task_id'])
                assert [(call['status'], call['tool']) for call in calls] == [
                    ('ok', 'skill'), ('ok', 'skill'), ('failed', 'skill'),
                ]
                assert '当前会话没有这份 Skill 正文的首页' in json.dumps(after_rejected_page, ensure_ascii=False)
                persisted, repeated, failed_page = (message for message in runtime.messages(selected['session_id'])
                                                    if message.role == 'tool')
                assert json.loads(failed_page.content)['status'] == 'failed'
                assert persisted.content == repeated.content
                saved = json.loads(persisted.content)
                assert saved['skill']['version'] == short_version
                assert saved['skill']['digest'] == library.detail(short_version)['digest']
                assert saved['skill']['offset'] == 0
                identity = {key: saved['skill'][key] for key in ('version', 'digest', 'rules_digest') if key in saved['skill']}
                assert runtime.task(selected['task_id'])['loaded_skills'] == [identity]
                assert runtime.artifacts(selected['task_id'])[0]['loaded_skills'] == [identity]
                assert list(runtime.skill_catalog(selected['task_id'])) == ['short', 'read-plan', 'z-budget-probe']
                next_task = wait('runtime-submit', '核对 Skill 目录优先级', '--project-key', str(skill_project),
                                 '--start-paused', '--model-call-limit', '0')
                assert list(runtime.skill_catalog(next_task['task_id'])) == ['short', 'read-plan', 'z-budget-probe']
                assert list(runtime.skill_catalog(before_manual['task_id'])) == ['read-plan', 'short', 'z-budget-probe']
                assert '# 调用核对' in saved['summary']
                assert f'项目目录 {skill_project}' in saved['summary']
                assert runtime.permission_broker(selected['task_id']).capabilities == frozenset()

                failed_catalog_id = str(wait('runtime-submit', '核对 Skill 目录刷新故障',
                                             '--project-key', str(skill_project), '--start-paused')['task_id'])
                expires = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
                allowed = cli('runtime-authorize', failed_catalog_id, '--capability', 'document.read',
                              '--expires-at', expires)
                assert allowed.returncode == 0, allowed.stderr
                resumed = cli('runtime-resume', failed_catalog_id)
                assert resumed.returncode == 0, resumed.stderr
                wait('runtime-show', failed_catalog_id, status='completed')
                degraded, = catalog_failure_packets
                assert [tool['function']['name'] for tool in degraded['tools']] == ['read']
                assert runtime.tool_calls(int(failed_catalog_id)) == []

                touched = workspace / 'nested-discovery'
                touched.mkdir()
                material = touched / 'notes.]xt'
                material.write_text('子目录合成材料', encoding='utf-8')
                (state / 'workspace-alias').symlink_to(workspace, target_is_directory=True)
                project_flags = ('--project-key', str(workspace))
                scoped = tmp_path / 'path-reader'
                scoped.mkdir()
                (scoped / 'SKILL.md').write_text(
                    '---\npaths: "nested-discovery/**/[^x]otes.[]t,x]xt, reports/**/*.md"\n---\n# 路径读取流程\n',
                    encoding='utf-8')
                scoped_version = wait('install-skill', str(scoped))['version']
                wait('enable-installed-skill', str(workspace), scoped_version)
                before = cli('runtime-chat', *project_flags, input_text='/skills\n/exit\n')
                assert before.returncode == 0 and 'discovered-reader' not in before.stdout
                task_id = str(wait('runtime-submit', '运行工具用例 动态子目录用例', *project_flags,
                                   '--start-paused', '--model-call-limit', '1')['task_id'])
                pending = cli('runtime-chat', task_id, *project_flags, input_text='/reload-skills\n/exit\n')
                assert pending.returncode == 0 and 'discovered-reader' not in pending.stdout, pending.stdout
                expires = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
                granted = cli('runtime-authorize', task_id, '--capability', 'document.read',
                              '--read-file', str(material), '--expires-at', expires)
                assert granted.returncode == 0, granted.stderr
                resumed = cli('runtime-resume', task_id)
                assert resumed.returncode == 0, resumed.stderr
                wait('runtime-show', task_id, status='completed')
                call, = runtime.tool_calls(int(task_id))
                assert call['status'] == 'ok'
                before_read, after_read = discovery_packets
                assert all(tool['function']['name'] != 'skill' for tool in before_read.get('tools', []))
                offered, = [tool['function'] for tool in after_read['tools'] if tool['function']['name'] == 'skill']
                assert 'path-reader' in offered['description']
                reopened_chat = cli('runtime-chat', task_id, *project_flags,
                                    input_text='/branch 路径续接核对\n续接核对已激活的路径 Skill\n/exit\n')
                assert reopened_chat.returncode == 0, reopened_chat.stderr
                first_resumed, = resumed_skill_packets
                resumed_tool, = [tool['function'] for tool in first_resumed['tools']
                                 if tool['function']['name'] == 'skill']
                assert 'path-reader' in resumed_tool['description']
                before_creation = len(model_calls)
                discovered_skill = touched / '.claude' / 'skills' / 'discovered-reader'
                discovered_skill.mkdir(parents=True)
                (discovered_skill / 'SKILL.md').write_text('# 根据子目录材料整理\n', encoding='utf-8')
                listed = cli('runtime-chat', task_id, *project_flags, input_text='/reload-skills\n/exit\n')
                assert listed.returncode == 0 and 'discovered-reader  待导入' in listed.stdout, listed.stdout
                assert len(model_calls) == before_creation
                branch = cli('runtime-chat', task_id, *project_flags, input_text='/branch 核对 分支\n/reload-skills\n/exit\n')
                assert branch.returncode == 0 and 'discovered-reader  待导入' in branch.stdout, branch.stdout
                reopened = cli('runtime-chat', *project_flags, input_text='/resume 核对 分支\n/reload-skills\n/exit\n')
                assert reopened.returncode == 0 and 'discovered-reader  待导入' in reopened.stdout, reopened.stdout
                renamed = cli('runtime-chat', *project_flags,
                              input_text='/resume 核对 分支\n/rename 新 核对会话\n/exit\n')
                assert renamed.returncode == 0 and '[新 核对会话] 你 > ' in renamed.stdout, renamed.stdout
                after_rename = cli('runtime-chat', *project_flags,
                                   input_text='/resume 新 核对会话\n/reload-skills\n/exit\n')
                assert after_rename.returncode == 0 and 'discovered-reader  待导入' in after_rename.stdout, after_rename.stdout
                unrelated = cli('runtime-chat', *project_flags, input_text='/skills\n/exit\n')
                assert unrelated.returncode == 0 and 'discovered-reader' not in unrelated.stdout
                discovery_history = wait('runtime-submit', '准备核对目录发现的分支边界', *project_flags,
                                         '--start-paused', '--model-call-limit', '2')
                discovery_id = str(discovery_history['task_id'])
                allowed = cli('runtime-authorize', discovery_id, '--capability', 'document.read',
                              '--read-file', str(material), '--expires-at', expires)
                assert allowed.returncode == 0, allowed.stderr
                assert cli('runtime-resume', discovery_id).returncode == 0
                wait('runtime-show', discovery_id, status='completed')
                early_reply, = runtime.artifacts(int(discovery_id))
                later = cli('runtime-chat', discovery_id, *project_flags,
                            input_text='运行工具用例 动态子目录用例\n/exit\n')
                assert later.returncode == 0 and '状态：completed' in later.stdout, later.stdout
                early_branch = cli('runtime-chat', discovery_id, *project_flags,
                                   input_text=f"/fork {early_reply['id']}\n/reload-skills\n/exit\n")
                assert early_branch.returncode == 0, early_branch.stderr
                assert 'discovered-reader' not in early_branch.stdout
                late_branch = cli('runtime-chat', discovery_id, *project_flags,
                                  input_text='/branch 读取后的分支\n/reload-skills\n/exit\n')
                assert late_branch.returncode == 0 and 'discovered-reader  待导入' in late_branch.stdout
                root_source = workspace / '.claude' / 'skills' / 'discovered-reader'
                root_source.mkdir(parents=True)
                (root_source / 'SKILL.md').write_text('# 普通项目根核对流程\n', encoding='utf-8')
                root_reader = wait('install-skill', str(root_source))['version']
                qualified = 'nested-discovery:discovered-reader'
                imported = cli('runtime-chat', task_id, *project_flags,
                               input_text=f'/{qualified} 核对普通目录流程\ny\n/exit\n')
                assert imported.returncode == 0, imported.stderr
                nested_reader = runtime.task(runtime.interactive_sessions()[0]['task_id'])['skill_version']
                wait('enable-installed-skill', str(workspace), root_reader)
                wait('enable-installed-skill', str(workspace), nested_reader)
                nested_task = wait('runtime-submit', '运行工具用例 普通目录限定 Skill 用例', *project_flags)
                wait('runtime-show', str(nested_task['task_id']), status='completed')
                request, result = nested_skill_packets[-2:]
                description = next(tool['function']['description'] for tool in request['tools']
                                   if tool['function']['name'] == 'skill')
                assert f'{qualified}：适用目录 nested-discovery。' in description
                assert 'project-' not in description
                assert '# 根据子目录材料整理' in json.dumps(result['messages'], ensure_ascii=False)
                loaded, = runtime.tool_calls(nested_task['task_id'])
                assert loaded['status'] == 'ok'
                assert runtime.skill_catalog(nested_task['task_id'])[qualified]['version'] == nested_reader
                subprocess.run(['git', 'init', '-q', str(workspace)], check=True)

                for capability, case, expected_reason, expected_content in (
                    (None, '写入用例', 'permission_not_authorized', None),
                    ('artifact.write', '越界用例', 'write_path_outside_authorized_roots', None),
                    ('artifact.write', '写入用例', None, '草稿'),
                    ('document.read', '读取用例', None, '草稿'),
                    ('document.read', '批次停止用例', None, '草稿'),
                    ('shell.command', '命令用例', None, str(workspace)),
                    ('artifact.edit', '编辑用例', None, '修订稿'),
                ):
                    task_id = str(wait('runtime-submit', f'运行工具用例 {case}', '--start-paused')['task_id'])
                    paused = wait('runtime-show', task_id, status='paused')
                    assert paused['permission']['state'] == 'declared'
                    if capability:
                        expires = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
                        granted = cli('runtime-authorize', task_id, '--capability', capability,
                                      '--expires-at', expires)
                        assert granted.returncode == 0, granted.stderr
                    resumed = cli('runtime-resume', task_id)
                    assert resumed.returncode == 0, resumed.stderr
                    if case == '读取用例':
                        try:
                            assert hook_preview_ready.wait(10)
                            context_file, = (state / 'hook-context').rglob('*.txt')
                            cli('runtime-authorize', task_id, '--capability', 'document.read',
                                '--read-file', str(context_file), '--expires-at', expires).check_returncode()
                        finally:
                            hook_file_authorized.set()
                    expected_status = 'blocked' if capability is None or case == '批次停止用例' else 'completed'
                    final = wait('runtime-show', task_id, status=expected_status)
                    calls = runtime.tool_calls(int(task_id))
                    call = calls[0]
                    if capability is None:
                        assert final['pending_initial_authorization'] == {'tool': 'write', 'tool_record_id': call['id']}
                    assert final['tool_calls'] == (0 if expected_reason else 2 if case == '读取用例' else 1), (case, call['reason'])
                    if expected_reason:
                        assert (call['status'], call['reason']) == ('denied', expected_reason)
                        assert not target.exists()
                    else:
                        assert call['status'] == 'ok'
                        if case in {'读取用例', '命令用例', '批次停止用例'}:
                            messages = runtime.messages(runtime.latest_session(int(task_id))['id'])
                            result = next(message for message in messages if message.role == 'tool')
                            assert expected_content in result.content
                            if case == '读取用例':
                                observation = json.loads(fault_gate.with_name('read-observer.json').read_text())
                                assert observation == {'path': str(workspace / 'draft.txt')}
                                failures = [event['detail'] for event in runtime.events(int(task_id))
                                            if event['type'] == 'runtime_hook_failed']
                                assert failures == [{'hook': 'after_tool_call', 'error': 'RuntimeError'}]
                                assert ['CLI 批次补充证据' in json.dumps(packet['messages'], ensure_ascii=False)
                                        for packet in read_packets] == [False, True, True]
                                reminder, = (message for message in messages if message.role == 'hook_context')
                                assert 'CLI 批次补充证据' in reminder.content
                                packet = json.dumps(read_packets[1]['messages'], ensure_ascii=False)
                                assert packet.index('CLI 批次补充证据') < packet.index('CLI 第二条补充')
                                context_file, = (state / 'hook-context').rglob('*.txt')
                                assert str(context_file) in packet and '完整正文末尾' not in packet
                                assert context_file.read_text() == 'CLI 批次补充证据' + '甲' * 10000 + '完整正文末尾'
                                assert calls[1]['status'] == 'ok'
                                returned, = (message for message in read_packets[-1]['messages']
                                             if message.get('tool_call_id') == 'call-runtime-read-hook-file')
                                assert '完整正文末尾' in returned['content']
                                fork = cli('runtime-chat', task_id, input_text='/branch Hook 正文核对\n/exit\n')
                                assert fork.returncode == 0, fork.stderr
                                match = re.search(r'已打开分支会话 #(\d+)', fork.stdout)
                                assert match, fork.stdout
                                branch_session = int(match[1])
                                assert runtime.has_hook_context_file(branch_session, context_file)
                                assert runtime.permission(runtime.session(branch_session)['task_id'])['capabilities'] == []
                            if case == '批次停止用例':
                                assert len(blocked_read_packets) == 1
                                status = cli('runtime-status', task_id)
                                assert status.returncode == 0 and '请核对读取结果' in status.stdout
                        else:
                            assert target.read_text(encoding='utf-8') == expected_content
                    assert (state / 'api.token').read_bytes() == token
                long_read = '长文分行便于核对工具投影\n' * 1000 + '原始结果结尾'
                (workspace / 'batch-long.txt').write_text(long_read, encoding='utf-8')
                task_id = str(wait('runtime-submit', '运行工具用例 批次裁剪用例', '--start-paused')['task_id'])
                expires = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
                cli('runtime-authorize', task_id, '--capability', 'document.read',
                    '--expires-at', expires).check_returncode()
                cli('runtime-resume', task_id).check_returncode()
                assert wait('runtime-show', task_id, status='completed')['tool_calls'] == 5
                projection_observed = fault_gate.with_name('tool-projection-observed')
                assert projection_observed.read_text(encoding='utf-8') == task_id
                assert sum(event['type'] == 'pi_context_compacted' for event in runtime.events(int(task_id))) == 1
                _, projected_request = projected_read_packets
                visible = {message['tool_call_id']: [{'type': 'text', 'text': message['content']}]
                           for message in projected_request['messages'] if message['role'] == 'tool'}
                observed = json.loads(fault_gate.with_name('projected-batch.json').read_text(encoding='utf-8'))
                assert len(visible) == 5 and observed == visible
                assert any('工具结果已截断' in blocks[0]['text'] or '已移出当前上下文' in blocks[0]['text']
                           for blocks in visible.values())
                tool_messages = runtime.messages(runtime.latest_session(int(task_id))['id'])
                assert sum(message.role == 'tool' and '原始结果结尾' in message.content for message in tool_messages) == 5
                block_projection = fault_gate.with_name('block-tool-projection')
                block_projection.touch()
                try:
                    before = len(projected_read_packets)
                    blocked_id = str(wait('runtime-submit', '运行工具用例 批次裁剪用例', '--start-paused')['task_id'])
                    cli('runtime-authorize', blocked_id, '--capability', 'document.read',
                        '--expires-at', expires).check_returncode()
                    cli('runtime-resume', blocked_id).check_returncode()
                    wait('runtime-show', blocked_id, status='context_limit')
                finally:
                    block_projection.unlink()
                assert len(projected_read_packets) == before + 1
                blocked_status = cli('runtime-status', blocked_id).stdout
                assert '请先核对裁剪后的工具结果' in blocked_status
                assert '（该请求未派发）' in blocked_status
                blocked_usage = wait('runtime-show', blocked_id)['usage']
                assert blocked_usage['pi_context_view']['blocked_reason'] == 'context_compaction_blocked'
                assert [call['status'] for call in runtime.tool_calls(int(blocked_id))] == ['ok'] * 5
                assert not any(event['type'] == 'pi_context_compacted' for event in runtime.events(int(blocked_id)))
                assert projection_observed.read_text(encoding='utf-8') == task_id
                if mcp_enabled:
                    without_grant = str(wait('runtime-submit', '运行工具用例 MCP 未授权用例')['task_id'])
                    wait('runtime-show', without_grant, status='completed')
                    assert not any(event['type'] == 'mcp_started' for event in runtime.events(int(without_grant)))
                    source = workspace / 'frozen.txt'
                    source.write_text('来自 Runtime 显式授权的文件')
                    task_id = str(wait('runtime-submit', '运行工具用例 MCP 读取用例', '--start-paused')['task_id'])
                    expires = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
                    unknown = cli('runtime-authorize', task_id, '--capability', 'mcp:missing:echo',
                                  '--expires-at', expires)
                    assert unknown.returncode != 0 and 'MCP 能力未注册' in unknown.stderr
                    granted = cli('runtime-authorize', task_id, '--capability', mcp_capability,
                                  '--capability', 'document.read', '--read-file', str(source), '--expires-at', expires)
                    assert granted.returncode == 0, granted.stderr
                    cli('runtime-resume', task_id).check_returncode()
                    wait('runtime-show', task_id, status='completed')
                    call, = runtime.tool_calls(int(task_id))
                    assert (call['tool'], call['status']) == (mcp_capability, 'ok')
                    session = runtime.latest_session(int(task_id))['id']
                    result, = (message for message in runtime.messages(session) if message.role == 'tool')
                    observed = json.loads(json.loads(result.content)['summary'])
                    assert observed['input'] == source.read_text()
                    assert not observed['writable'] and not observed['host_visible']
                    events = [event['type'] for event in runtime.events(int(task_id))]
                    assert 'mcp_runtime_identity' in events and 'mcp_closed' in events

                # 命令已经执行，结果尚未入库；崩溃恢复必须保留未知状态而不能自动重放。
                fault_gate.touch()
                task_id = str(wait('runtime-submit', '运行工具用例 中断用例', '--background', '--start-paused',
                                   '--model-call-limit', '2')['task_id'])
                expires = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
                cli('runtime-authorize', task_id, '--capability', 'shell.command', '--expires-at', expires).check_returncode()
                cli('runtime-resume', task_id).check_returncode()
                marker = fault_marker
                deadline = monotonic() + 8
                while not marker.exists() and monotonic() < deadline:
                    sleep(0.02)
                assert marker.read_text() == '执行\n'
                dispatched, = runtime.tool_calls(int(task_id))
                assert dispatched['status'] == 'dispatched'
                service.kill()
                service.wait(timeout=5)
                legacy_task = runtime.create_task('迁移旧 Hook 引用')
                legacy_session = runtime.create_session(legacy_task)
                runtime.append_message(legacy_session, Message('user', '保留旧 Hook 文件'))
                body = '甲' * 10_001
                legacy_file = runtime.save_hook_context_file(legacy_session, body.encode())
                runtime.append_message(legacy_session, Message('hook_context',
                    f'<system-reminder>\n工具批次 Hook 附加上下文：\n完整附加上下文已保存至 {legacy_file}。'
                    f'以下为开头预览。\n{body[:2000]}\n</system-reminder>'))
                runtime.complete_reply(legacy_task, legacy_session, '原会话已完成', turn_detail={})
                legacy_branch = RuntimeService(runtime, lambda: None).fork(legacy_task)
                with runtime.store.session() as db:
                    db.execute("DELETE FROM runtime_schema_migrations WHERE name IN "
                               "('legacy_hook_context_files','legacy_hook_context_forks')")
                service = start(log)
                waiting = wait('runtime-show', task_id, status='awaiting_user')
                assert runtime.has_hook_context_file(legacy_branch.session_id, legacy_file)
                fork = cli('runtime-chat', str(legacy_branch.task_id), input_text='/branch 旧 Hook 核对\n/exit\n')
                assert fork.returncode == 0, fork.stderr
                match = re.search(r'已打开分支会话 #(\d+)', fork.stdout)
                assert match, fork.stdout
                migrated_session = int(match[1])
                assert runtime.has_hook_context_file(migrated_session, legacy_file)
                assert runtime.permission(runtime.session(migrated_session)['task_id'])['capabilities'] == []
                record_id = dispatched['id']
                assert waiting['pending_confirmation']['id'] == record_id
                assert waiting['mode'] == 'background'
                pending_trace = wait('runtime-trace', task_id)
                independent = str(wait('runtime-submit', '工具结果等待确认期间处理独立任务', '--background')['task_id'])
                independent_done = wait('runtime-show', independent, status='completed')
                assert independent_done['mode'] == 'background' and independent_done['result']
                assert wait('runtime-show', task_id)['pending_confirmation']['id'] == record_id
                assert wait('runtime-trace', task_id) == pending_trace
                assert marker.read_text() == '执行\n'
                assert cli('runtime-recover', task_id).returncode != 0
                assert cli('runtime-retry', task_id).returncode != 0
                assert cli('runtime-resolve', task_id, 'cancelled').returncode != 0
                models = state / 'pi/models.json'
                original_config = models.read_text()
                changed_config = json.loads(original_config)
                changed_config['providers']['fixture']['models'][0]['contextWindow'] = 4096
                models.write_text(json.dumps(changed_config))
                blocked = cli('runtime-resolve', task_id, 'succeeded', '--tool-record-id', str(record_id))
                assert blocked.returncode != 0
                assert 'API error 409: 冻结的模型配置已变化' in blocked.stderr
                assert wait('runtime-show', task_id)['status'] == 'awaiting_user'
                trace = wait('runtime-trace', task_id)
                before, = trace['model_calls']
                assert trace['tool_calls'][0]['resolution'] is None

                models.write_text(original_config)
                settings.write_text(valid_settings)
                cli('runtime-resolve', task_id, 'succeeded', '--tool-record-id', str(record_id)).check_returncode()
                completed = wait('runtime-show', task_id, status='completed')
                assert completed['result'] == '工具用例结束'
                trace = wait('runtime-trace', task_id)
                first, continued = trace['model_calls']
                assert first == before
                assert continued['status'] == 'completed'
                assert (continued['session_id'], continued['attempt_id']) == (first['session_id'], first['attempt_id'])
                call, = trace['tool_calls']
                assert (call['id'], call['status'], call['reason'], call['resolution']) == (
                    record_id, 'unknown', 'tool_result_missing', 'succeeded')
                assert marker.read_text() == '执行\n'

                project_key = '合成周报项目'
                binding = wait('--source', 'weekly', 'bind-project-skill', project_key, bound_weekly)
                assert binding['skill_version'] == bound_weekly
                chat = cli('runtime-chat', '--project-key', project_key,
                           input_text='/reload-skills\n/weekly 核对项目固定版本\n/exit\n')
                assert chat.returncode == 0, chat.stderr
                assert f'$weekly  {bound_weekly}' in chat.stdout
                selected = runtime.task(runtime.interactive_sessions()[0]['task_id'])
                assert selected['goal'] == '核对项目固定版本' and selected['status'] == 'completed'
                assert selected['skill_version'] == bound_weekly
                wait('--source', 'weekly', 'unbind-project-skill', project_key)
                assert wait('runtime-show', str(selected['id']))['skill_version'] == bound_weekly

                personal_source = tmp_path / 'test-home' / '.personal-ai' / 'skills' / 'personal-priority'
                project_source = project / '.claude' / 'skills' / 'project-priority'
                personal_source.mkdir(parents=True)
                project_source.mkdir(parents=True)
                (personal_source / 'SKILL.md').write_text('---\nname: priority-reader\n---\n# 个人目录优先核对\n',
                                                          encoding='utf-8')
                (project_source / 'SKILL.md').write_text('---\nname: priority-reader\n---\n# 项目目录同名核对\n',
                                                         encoding='utf-8')
                project_version = wait('install-skill', str(project_source))['version']
                chat = cli('runtime-chat', '--project-key', str(project),
                           input_text='/skills\n/priority-reader 核对同名来源\ny\n/exit\n')
                assert chat.returncode == 0, chat.stderr
                assert f'首次调用将导入外部 Skill {personal_source}' in chat.stdout
                assert f'首次调用将导入外部 Skill {project_source}' not in chat.stdout
                assert f'$project-priority  {project_version}' in chat.stdout
                selected = runtime.task(runtime.interactive_sessions()[0]['task_id'])
                assert selected['goal'] == '核对同名来源' and selected['status'] == 'completed'
                installed = library.detail(selected['skill_version'])
                assert installed['source']['path'] == str(personal_source)
                assert installed['alias'] != 'priority-reader'
                chat = cli('runtime-chat', '--project-key', str(project),
                           input_text='/reload-skills\n/priority-reader 再次核对同名来源\n/exit\n')
                assert chat.returncode == 0, chat.stderr
                assert '首次调用将导入外部 Skill' not in chat.stdout
                repeated_session = runtime.interactive_sessions()[0]
                repeated = runtime.task(repeated_session['task_id'])
                assert repeated['goal'] == '再次核对同名来源' and repeated['status'] == 'completed'
                assert repeated['skill_version'] == selected['skill_version']

                wait('enable-installed-skill', str(project), project_version)
                wait('enable-installed-skill', str(project), repeated['skill_version'])
                priority = wait('runtime-submit', '运行工具用例 个人优先 Skill 用例', '--project-key', str(project))
                wait('runtime-show', str(priority['task_id']), status='completed')
                priority_request, priority_result = personal_skill_packets
                skill_tool = next(tool['function'] for tool in priority_request['tools'] if tool['function']['name'] == 'skill')
                assert 'priority-reader：# 个人目录优先核对' in skill_tool['description']
                assert 'project-priority：# 项目目录同名核对' in skill_tool['description']
                assert installed['alias'] not in skill_tool['description']
                assert '# 个人目录优先核对' in json.dumps(priority_result['messages'], ensure_ascii=False)
                assert '# 项目目录同名核对' not in json.dumps(priority_result['messages'], ensure_ascii=False)
                catalog = runtime.skill_catalog(priority['task_id'])
                assert catalog['priority-reader']['version'] == repeated['skill_version']
                assert catalog['project-priority']['version'] == project_version
                wait('disable-installed-skill', str(project), repeated['skill_version'])
                wait('disable-installed-skill', str(project), project_version)

                alternate_source = personal_source.parent / 'priority-reader'
                alternate_source.mkdir()
                (alternate_source / 'SKILL.md').write_text(
                    '---\nname: personal-declared-reader\n---\n# 个人目录别名核对\n', encoding='utf-8')
                alternate_version = wait('install-skill', str(alternate_source))['version']
                staging_source = personal_source.parent / 'staging-priority-reader'
                staging_source.mkdir()
                (staging_source / 'SKILL.md').write_text(
                    '---\nname: priority-reader\n---\n# 备用名称冲突核对\n', encoding='utf-8')
                staging_version = wait('install-skill', str(staging_source), '--alias', staging_source.name)['version']
                wait('enable-installed-skill', str(project), staging_version)
                wait('enable-installed-skill', str(project), project_version)
                wait('enable-installed-skill', str(project), alternate_version)
                alternate_task = wait('runtime-submit', '运行工具用例 个人优先 Skill 用例', '--project-key', str(project))
                wait('runtime-show', str(alternate_task['task_id']), status='completed')
                alternate_request, alternate_result = personal_skill_packets[-2:]
                skill_tool = next(tool['function'] for tool in alternate_request['tools'] if tool['function']['name'] == 'skill')
                listing = skill_tool['description'].splitlines()
                aliases = {line.partition('：')[0]: line.partition('：')[2] for line in listing}
                assert sorted([aliases['priority-reader'], aliases['personal-declared-reader']]) == [
                    '', '# 个人目录别名核对',
                ]
                assert 'project-priority：# 项目目录同名核对' in skill_tool['description']
                assert '# 个人目录别名核对' in json.dumps(alternate_result['messages'], ensure_ascii=False)
                catalog = runtime.skill_catalog(alternate_task['task_id'])
                assert catalog['priority-reader']['version'] == catalog['personal-declared-reader']['version'] == alternate_version
                assert catalog['project-priority']['version'] == project_version
                assert catalog[staging_source.name]['version'] == staging_version
                assert '# 备用名称冲突核对' not in json.dumps(alternate_result['messages'], ensure_ascii=False)
                wait('disable-installed-skill', str(project), staging_version)
                wait('uninstall-skill', staging_version, '--confirm')
                wait('disable-installed-skill', str(project), alternate_version)
                wait('disable-installed-skill', str(project), project_version)
                wait('uninstall-skill', alternate_version, '--confirm')

                (personal_source / 'SKILL.md').write_text(
                    '---\nname: priority-reader\narguments: [issue, branch]\n---\n# 更新后的个人正文\n分支 [$branch]\n',
                    encoding='utf-8',
                )
                updated_version = wait('install-skill', str(personal_source))['version']
                assert updated_version != repeated['skill_version']
                chat = cli('runtime-chat', str(repeated['id']), '--project-key', str(project),
                           input_text='/reload-skills\n继续核对原任务\n/priority-reader 用新版本核对\n/exit\n')
                assert chat.returncode == 0, chat.stderr
                assert f'$priority-reader  {updated_version}' in chat.stdout
                renewed = runtime.task(runtime.interactive_sessions()[0]['task_id'])
                assert renewed['goal'] == '用新版本核对' and renewed['status'] == 'completed'
                assert renewed['skill_version'] == updated_version
                assert any(block['text'].endswith('分支 []\n') for block in ast.literal_eval(model_calls[-1]))
                assert 'ARGUMENTS: 用新版本核对' not in model_calls[-1]
                original = runtime.task(repeated['id'])
                assert original['skill_version'] == repeated['skill_version']
                assert any(item.role == 'user' and item.content == '继续核对原任务'
                           for item in runtime.messages(repeated_session['session_id']))

                main_checkout = tmp_path / 'main\n\ncheckout'
                worktree = tmp_path / 'linked\n\ncheckout'
                subprocess.run(['git', 'init', '-q', str(main_checkout)], check=True)
                subprocess.run(['git', '-C', str(main_checkout), '-c', 'user.name=Fixture',
                                '-c', 'user.email=fixture@example.invalid', 'commit', '-q',
                                '--allow-empty', '-m', 'fixture'], check=True)
                subprocess.run(['git', '-C', str(main_checkout), 'worktree', 'add', '-q',
                                '--detach', str(worktree)], check=True)
                shared = main_checkout / '.claude/skills/shared-reader'
                shared.mkdir(parents=True)
                (shared / 'SKILL.md').write_text('# 主检出技能\n', encoding='utf-8')
                chat = cli('runtime-chat', '--project-key', str(worktree),
                           input_text='/reload-skills\n/shared-reader 核对关联检出\ny\n/exit\n')
                assert chat.returncode == 0, chat.stderr
                assert 'shared-reader  待导入' in chat.stdout
                assert f'首次调用将导入外部 Skill {shared}' in chat.stdout
                selected = runtime.task(runtime.interactive_sessions()[0]['task_id'])
                assert selected['goal'] == '核对关联检出' and selected['status'] == 'completed'
                assert library.detail(selected['skill_version'])['source']['path'] == str(shared)
                session = runtime.interactive_sessions()[0]
                listing = cli('runtime-chat', cwd=main_checkout,
                              input_text='/resume --worktrees\n\n/exit\n')
                assert listing.returncode == 0, listing.stderr
                assert f"#{session['session_id']}  completed  {session['title']}" in listing.stdout
                renamed = cli('runtime-chat', str(selected['id']), cwd=worktree,
                              input_text='/rename 工作树核对\n/exit\n')
                assert renamed.returncode == 0 and '工作树核对' in renamed.stdout
                reopened = cli('runtime-chat', cwd=main_checkout,
                               input_text='/resume 工作树核对\n/exit\n')
                assert reopened.returncode == 0, reopened.stderr
                assert '你 > 核对关联检出' in reopened.stdout
                for args, cwd, stdin in (
                    (['--resume', '工作树核对'], main_checkout, '/exit\n'),
                    (['--resume', '树核对'], main_checkout, f"{session['session_id']}\n/exit\n"),
                    (['--resume', str(session['session_id'])], worktree, '/exit\n'),
                    (['--resume'], worktree, f"{session['session_id']}\n/exit\n"),
                ):
                    startup = cli('runtime-chat', *args, cwd=cwd, input_text=stdin)
                    assert startup.returncode == 0, startup.stderr
                    assert '你 > 核对关联检出' in startup.stdout

                from_directory = main_checkout / 'frontend'
                original_directory = worktree / 'backend' / 'jobs'
                from_directory.mkdir()
                original_directory.mkdir(parents=True)
                original_skill = original_directory / '.claude' / 'skills' / 'jobs-reader'
                original_skill.mkdir(parents=True)
                (original_skill / 'SKILL.md').write_text('# 核对后台作业\n', encoding='utf-8')
                nested = wait('runtime-submit', '不同子目录会话', '--project-key', str(original_directory),
                              '--start-paused', '--model-call-limit', '0')
                nested_id = nested['task_id']
                named = cli('runtime-chat', str(nested_id), cwd=original_directory,
                            input_text='/rename 后台作业会话\n/exit\n')
                assert named.returncode == 0, named.stderr
                found = cli('runtime-chat', '--resume', '后台作业会话', cwd=from_directory,
                            input_text='/skills\n/exit\n')
                assert found.returncode == 0, found.stderr
                assert '你 > 不同子目录会话' in found.stdout
                assert str(original_skill) in found.stdout

                frontend = worktree / 'frontend'
                local = frontend / '.claude/skills/shared-reader'
                local.mkdir(parents=True)
                (local / 'SKILL.md').write_text('# 关联检出前端核对流程\n', encoding='utf-8')
                qualified = 'frontend:shared-reader'
                imported = cli('runtime-chat', cwd=frontend,
                               input_text=f'/skills\n/{qualified} 核对关联检出前端\ny\n/exit\n')
                assert imported.returncode == 0, imported.stderr
                assert f'$shared-reader  {selected["skill_version"]}' in imported.stdout
                assert f'{qualified}  待导入' in imported.stdout
                assert f'首次调用将导入外部 Skill {local}' in imported.stdout
                frontend_task = runtime.task(runtime.interactive_sessions()[0]['task_id'])
                assert frontend_task['goal'] == '核对关联检出前端' and frontend_task['status'] == 'completed'
                assert library.detail(frontend_task['skill_version'])['source']['path'] == str(local)
                wait('enable-installed-skill', str(worktree), selected['skill_version'])
                wait('enable-installed-skill', str(worktree), frontend_task['skill_version'])
                frontend.rename(tmp_path / 'archived-worktree-frontend')
                loaded_task = wait('runtime-submit', '运行工具用例 工作树限定 Skill 用例',
                                   '--project-key', str(worktree))
                wait('runtime-show', str(loaded_task['task_id']), status='completed')
                request, result = nested_skill_packets[-2:]
                description = next(tool['function']['description'] for tool in request['tools']
                                   if tool['function']['name'] == 'skill')
                assert 'shared-reader：# 主检出技能' in description
                assert f'{qualified}：适用目录 frontend。' in description
                assert 'project-' not in description
                loaded, = runtime.tool_calls(loaded_task['task_id'])
                assert loaded['status'] == 'ok'
                assert '# 关联检出前端核对流程' in json.dumps(result['messages'], ensure_ascii=False)
                catalog = runtime.skill_catalog(loaded_task['task_id'])
                assert catalog['shared-reader']['version'] == selected['skill_version']
                assert catalog[qualified]['version'] == frontend_task['skill_version']

                moved_worktree = tmp_path / 'moved-worktree'
                nested_session = next(row['session_id'] for row in runtime.interactive_sessions()
                                      if row['task_id'] == nested_id)
                before_move = len(model_calls)
                unrelated = cli('runtime-chat', '--resume', str(nested_session), cwd=project,
                                input_text='/skills\n/exit\n')
                assert unrelated.returncode == 0, unrelated.stderr
                assert '你 > 不同子目录会话' in unrelated.stdout
                assert f'从原项目目录运行 runtime-chat --resume {nested_session}' in unrelated.stdout
                assert str(original_skill) not in unrelated.stdout
                recovered_scope = cli('runtime-chat', '--resume', str(nested_session), cwd=original_directory,
                                      input_text='/skills\n/exit\n')
                assert recovered_scope.returncode == 0, recovered_scope.stderr
                assert str(original_skill) in recovered_scope.stdout
                with subprocess.Popen([command[0], '-u', *command[1:], 'runtime-chat', '--resume',
                                       str(nested_session)], env=env, cwd=from_directory, stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as confirming:
                    try:
                        confirming.stdin.write('/jobs-reader 核对入口\n')
                        confirming.stdin.flush()
                        output = bytearray()
                        _read_terminal_until(confirming.stdout.fileno(), output, '确认导入并提交任务？')
                        subprocess.run(['git', '-C', str(main_checkout), 'worktree', 'move', str(worktree),
                                        str(moved_worktree)], check=True)
                        try:
                            stdout, stderr = confirming.communicate('y\n/skills\n/exit\n', timeout=5)
                            assert confirming.returncode == 0, stderr
                            assert '无法导入该会话的 Skill' in stdout
                            assert '无法列出该会话的 Skill' in stdout
                            moved = cli('runtime-chat', '--resume', str(nested_session), cwd=from_directory,
                                        input_text='/skills\n$jobs-reader 核对入口\n/exit\n')
                            assert moved.returncode == 0, moved.stderr
                            assert '你 > 不同子目录会话' in moved.stdout
                            assert '原工作树目录不可用' in moved.stdout
                            assert '无法调用该会话的 Skill' in moved.stdout
                            assert len(model_calls) == before_move
                        finally:
                            subprocess.run(['git', '-C', str(main_checkout), 'worktree', 'move', str(moved_worktree),
                                            str(worktree)], check=True)
                    finally:
                        if confirming.poll() is None:
                            confirming.terminate()

                before_naming = {row['task_id'] for row in runtime.interactive_sessions()}
                empty_named = cli('runtime-chat', '-n', '空会话标记', cwd=original_directory, input_text='/exit\n')
                assert empty_named.returncode == 0, empty_named.stderr
                assert {row['task_id'] for row in runtime.interactive_sessions()} == before_naming
                sibling = wait('runtime-submit', '选择器改：2026 同工作树兄弟目录', '--project-key', str(original_directory.parent),
                               '--start-paused', '--model-call-limit', '0')
                linked = wait('runtime-submit', '选择器改：关联工作树', '--project-key', str(from_directory),
                              '--start-paused', '--model-call-limit', '0')
                scope_labels = []
                for submitted in (sibling, linked):
                    scoped_row = next(row for row in runtime.interactive_sessions() if row['task_id'] == submitted['task_id'])
                    scope_labels.append(f"#{scoped_row['session_id']}  {scoped_row['status']}  {scoped_row['title']}".encode())
                sibling_label, linked_label = scope_labels
                fault_gate.with_name('fail-session-search').touch()
                text_scope = cli('runtime-chat', '--resume', cwd=original_directory,
                                 input_text=f"/选择器改\n/不存在的会话标题\n/\n/2026\n{sibling['session_id']}\n/exit\n")
                assert text_scope.returncode == 0, text_scope.stderr
                assert text_scope.stdout.count(sibling_label.decode()) >= 3
                assert linked_label.decode() not in text_scope.stdout
                assert '暂时无法刷新会话列表' in text_scope.stdout
                assert '没有匹配的会话' in text_scope.stdout
                assert '已清除会话搜索' in text_scope.stdout
                assert '搜索会话：2026' in text_scope.stdout
                assert '你 > 选择器改：2026 同工作树兄弟目录' in text_scope.stdout
                assert len(model_calls) == before_move
                subprocess.run(['git', 'checkout', '-q', '-b', 'picker-other'], cwd=original_directory, check=True)
                other_branch = wait('runtime-submit', '选择器改：其他分支', '--project-key', str(original_directory),
                                    '--start-paused', '--model-call-limit', '0')
                other_row = next(row for row in runtime.interactive_sessions() if row['task_id'] == other_branch['task_id'])
                other_label = f"#{other_row['session_id']}  {other_row['status']}  选择器改：其他分支"
                subprocess.run(['git', 'checkout', '-q', '-b', 'picker-current'], cwd=original_directory, check=True)
                fresh_named = cli('runtime-chat', '--name', '启动时命名', cwd=original_directory,
                                  input_text='启动命名首条问题\n/exit\n')
                assert fresh_named.returncode == 0, fresh_named.stderr
                before_picker = {row['task_id'] for row in runtime.interactive_sessions()}
                before_picker_calls = len(model_calls)
                master, terminal = pty.openpty()
                output = bytearray()
                try:
                    with subprocess.Popen([*command, 'runtime-chat', '--resume'], env=env, cwd=original_directory,
                                          stdin=terminal, stdout=terminal, stderr=terminal) as picker:
                        try:
                            _read_terminal_until(master, output, '启动时命名')
                            fresh_row = next(row for row in runtime.interactive_sessions() if row['title'] == '启动时命名')
                            _read_terminal_until(master, output, f"> #{fresh_row['session_id']}  completed  启动时命名")
                            assert sibling_label in output
                            assert linked_label not in output
                            os.write(master, b'\x12')
                            _read_terminal_until(master, output, '新会话名称，留空取消')
                            os.write(master, '选择器改名\r'.encode())
                            _read_terminal_until(master, output, '会话已命名为 选择器改名')
                            row = next(item for item in runtime.interactive_sessions() if item['title'] == '选择器改名')
                            highlighted = f"\x1b[?2004h\r\x1b[2K> #{row['session_id']}  completed  选择器改名"
                            _read_terminal_until(master, output, highlighted)
                            output.clear()
                            os.write(master, b'/')
                            _read_terminal_until(master, output, '搜索会话 > ')
                            os.write(master, '丢弃草稿\x1b'.encode())
                            _read_terminal_until(master, output, highlighted)
                            assert '搜索会话：丢弃草稿'.encode() not in output
                            output.clear()
                            os.write(master, b'2026\r')
                            _read_terminal_until(master, output, '搜索会话：2026')
                            _read_terminal_until(master, output, '> ' + sibling_label.decode())
                            output.clear()
                            os.write(master, b'\x1b')
                            _read_terminal_until(master, output, highlighted)
                            output.clear()
                            os.write(master, '\x1b[200~j\n\x02选择器改\x1b[201~'.encode())
                            _read_terminal_until(master, output, '搜索会话 > j↵选择器改')
                            assert '仅显示当前 Git 分支的会话。'.encode() not in output
                            assert '搜索会话：j'.encode() not in output
                            output.clear()
                            os.write(master, b'\x1b')
                            _read_terminal_until(master, output, highlighted)
                            output.clear()
                            os.write(master, b'/')
                            _read_terminal_until(master, output, '搜索会话 > ')
                            output.clear()
                            search_fault = fault_gate.with_name('fail-session-search')
                            search_fault.touch()
                            os.write(master, '选择器改\r'.encode())
                            _read_terminal_until(master, output, '暂时无法刷新会话列表')
                            _read_terminal_until(master, output, highlighted)
                            assert not search_fault.exists()
                            output.clear()
                            os.write(master, b'/')
                            _read_terminal_until(master, output, '搜索会话 > ')
                            os.write(master, '选择器改\r'.encode())
                            _read_terminal_until(master, output, '搜索会话：选择器改')
                            _read_terminal_until(master, output, highlighted)
                            assert other_label.encode() in output
                            for message, other_is_visible in (('仅显示当前 Git 分支的会话。', False),
                                                              ('显示所有 Git 分支的会话。', True)):
                                output.clear()
                                os.write(master, b'\x02')
                                _read_terminal_until(master, output, message)
                                _read_terminal_until(master, output, highlighted)
                                assert (other_label.encode() in output) == other_is_visible
                            for key, message, linked_visible in (
                                (b'\x17', '范围为当前仓库的所有工作树。', True),
                                (b'\x17', '已返回默认范围。', False),
                                (b'\x01', '范围为所有项目。', True),
                                (b'\x01', '已返回默认范围。', False),
                            ):
                                output.clear()
                                os.write(master, key)
                                _read_terminal_until(master, output, message)
                                _read_terminal_until(master, output, highlighted)
                                assert sibling_label in output
                                assert (linked_label in output) == linked_visible
                            output.clear()
                            os.write(master, b'\x1b')
                            _read_terminal_until(master, output, '已清除会话搜索。')
                            _read_terminal_until(master, output, highlighted)
                            output.clear()
                            os.write(master, b' ')
                            _read_terminal_until(master, output, '按 Esc 或回车返回选择器。')
                            assert f"会话 #{row['session_id']} 预览".encode() in output
                            assert '你 > 启动命名首条问题'.encode() in output
                            output.clear()
                            os.write(master, b'\r')
                            _read_terminal_until(master, output, highlighted)
                            output.clear()
                            os.write(master, f"{row['session_id']}\r".encode())
                            _read_terminal_until(master, output, '你 > 启动命名首条问题')
                            os.write(master, b'/exit\r')
                            assert picker.wait(timeout=5) == 0
                        finally:
                            if picker.poll() is None:
                                picker.terminate()
                finally:
                    os.close(terminal)
                    os.close(master)
                assert {row['task_id'] for row in runtime.interactive_sessions()} == before_picker
                assert len(model_calls) == before_picker_calls
                for submitted, directory in ((sibling, original_directory.parent), (linked, from_directory)):
                    duplicate = cli('runtime-chat', str(submitted['task_id']), cwd=directory,
                                    input_text='/rename 选择器改\n/exit\n')
                    assert duplicate.returncode == 0, duplicate.stderr
                    assert '会话已命名为 选择器改。' in duplicate.stdout
                master, terminal = pty.openpty()
                output = bytearray()
                try:
                    with subprocess.Popen([*command, 'runtime-chat', '--resume', '选择器改'], env=env,
                                          cwd=original_directory, stdin=terminal, stdout=terminal,
                                          stderr=terminal) as ambiguous:
                        try:
                            _read_terminal_until(master, output, highlighted)
                            assert '搜索会话：选择器改'.encode() in output
                            for submitted in (sibling, linked):
                                duplicate_row = next(item for item in runtime.interactive_sessions()
                                                     if item['task_id'] == submitted['task_id'])
                                assert f"#{duplicate_row['session_id']}  paused  选择器改".encode() in output
                            output.clear()
                            os.write(master, b'/')
                            _read_terminal_until(master, output, '搜索会话 > 选择器改')
                            output.clear()
                            os.write(master, '名\r'.encode())
                            _read_terminal_until(master, output, '搜索会话：选择器改名')
                            _read_terminal_until(master, output, highlighted)
                            os.write(master, b'\r')
                            _read_terminal_until(master, output, '你 > 启动命名首条问题')
                            os.write(master, b'/exit\r')
                            assert ambiguous.wait(timeout=5) == 0
                        finally:
                            if ambiguous.poll() is None:
                                ambiguous.terminate()
                finally:
                    os.close(terminal)
                    os.close(master)
                assert {row['task_id'] for row in runtime.interactive_sessions()} == before_picker
                assert len(model_calls) == before_picker_calls
                search_fault.write_text('选择器改名', encoding='utf-8')
                text_picker = cli('runtime-chat', '--resume', '选择器改', cwd=original_directory,
                                  input_text=f"选择器改名\n选择器改名\n{fresh_row['session_id']}\n/exit\n")
                assert text_picker.returncode == 0, text_picker.stdout + text_picker.stderr
                assert '搜索会话：选择器改\n' in text_picker.stdout
                before_retry, after_retry = text_picker.stdout.split('暂时无法刷新会话列表')
                original_label = f"#{duplicate_row['session_id']}  paused  选择器改"
                assert original_label in before_retry
                assert original_label in after_retry.split('搜索会话：选择器改名')[0]
                assert '搜索会话：选择器改名' in after_retry
                assert '你 > 启动命名首条问题' in after_retry
                assert not search_fault.exists()
                assert {row['task_id'] for row in runtime.interactive_sessions()} == before_picker
                assert len(model_calls) == before_picker_calls
                continued_named = cli('runtime-chat', '--resume', '选择器改名', '-n', '恢复时改名',
                                      cwd=original_directory, input_text='/exit\n')
                assert continued_named.returncode == 0, continued_named.stderr
                assert '你 > 启动命名首条问题' in continued_named.stdout
                named_branch = cli('runtime-chat', '--resume', '恢复时改名', '--fork-session', '--name', '命名分支',
                                   cwd=original_directory, input_text='/exit\n')
                assert named_branch.returncode == 0, named_branch.stderr
                named_rows = {row['title']: row for row in runtime.interactive_sessions()}
                assert named_rows['恢复时改名']['task_id'] != named_rows['命名分支']['task_id']

                cleared = cli('runtime-chat', str(nested_id), cwd=original_directory,
                              input_text='/clear\n清空后首条问题\n/clear 清空后会话归档\n再次清空的问题\n/exit\n')
                assert cleared.returncode == 0, cleared.stderr
                assert cleared.stdout.count('已打开空白对话。') == 2
                recent = {row['title']: row for row in runtime.interactive_sessions()}
                original = recent['后台作业会话']
                archived = recent['清空后会话归档']
                unnamed = recent['再次清空的问题']
                assert original['task_id'] == nested_id
                assert runtime.task(unnamed['task_id'])['session_name'] is None
                for row, expected in ((original, '不同子目录会话'), (archived, '清空后首条问题'),
                                      (unnamed, '再次清空的问题')):
                    assert [message['content'] for message in runtime.interactive_transcript(row['task_id'])
                            if message['role'] == 'user'] == [expected]
                reopened_archive = cli('runtime-chat', '--resume', '清空后会话归档', cwd=original_directory,
                                       input_text='/exit\n')
                assert reopened_archive.returncode == 0, reopened_archive.stderr
                assert '你 > 清空后首条问题' in reopened_archive.stdout

                local_session, other_session = [
                    wait('runtime-submit', prompt, '--project-key', str(cwd),
                         '--start-paused', '--model-call-limit', '0')['session_id']
                    for cwd, prompt in ((worktree, '同项目最新暂停会话'), (main_checkout, '其他项目更新的会话'))
                ]
                picked = cli('runtime-chat', '--resume', cwd=worktree,
                             input_text=f'{other_session}\n{local_session}\n/exit\n')
                assert picked.returncode == 0, picked.stderr
                assert '请从当前列表选择会话 ID' in picked.stdout
                assert '你 > 同项目最新暂停会话' in picked.stdout
                assert '你 > 其他项目更新的会话' not in picked.stdout
                continued = cli('runtime-chat', '--continue', cwd=worktree, input_text='/exit\n')
                assert continued.returncode == 0, continued.stderr
                assert '你 > 同项目最新暂停会话' in continued.stdout
                assert '其他项目更新的会话' not in continued.stdout
                contacted.clear()
                release.clear()
                try:
                    forked = cli('runtime-chat', str(selected['id']), cwd=worktree,
                                 input_text='/fork 核对运行中的后台会话\n/exit\n')
                    assert forked.returncode == 0, forked.stderr
                    fork_id = re.search(r'后台分支 #(\d+) 已提交', forked.stdout)[1]
                    assert contacted.wait(5)
                    running_tasks = {row['task_id'] for row in runtime.interactive_sessions()}
                    running_calls = len(model_calls)
                    for extra in ([], ['--fork-session']):
                        background = cli('runtime-chat', '--continue', *extra, cwd=worktree, input_text='/exit\n')
                        assert background.returncode == 1, background.stdout + background.stderr
                        assert f'/tasks {fork_id}' in background.stdout
                        assert '你 > 核对运行中的后台会话' not in background.stdout
                    background_session = next(row['session_id'] for row in runtime.interactive_sessions()
                                              if row['task_id'] == int(fork_id))
                    redirected = cli('runtime-chat', '--resume', str(background_session), cwd=worktree,
                                     input_text='管道输入不应提交\n/exit\n')
                    assert redirected.returncode == 1, redirected.stdout + redirected.stderr
                    assert f'/tasks {fork_id}' in redirected.stdout
                    assert '你 > 核对运行中的后台会话' not in redirected.stdout

                    master, terminal = pty.openpty()
                    output = bytearray()

                    try:
                        with subprocess.Popen([*command, 'runtime-chat', '--resume'],
                                              env=env, cwd=worktree, stdin=terminal, stdout=terminal,
                                              stderr=terminal) as attached:
                            try:
                                marker = f'\x1b[?2004h\r\x1b[2K> #{background_session}  running  [后台]'
                                _read_terminal_until(master, output, marker)
                                os.write(master, b'\r')
                                _read_terminal_until(master, output, 'Esc 中断')
                                _read_terminal_until(master, output, '你 > 核对运行中的后台会话')
                                os.write(master, b'\x07')
                                _read_terminal_until(master, output, f'任务 #{fork_id} 继续运行。')
                                os.write(master, b'/exit\r')
                                assert attached.wait(timeout=5) == 0
                            finally:
                                if attached.poll() is None:
                                    attached.terminate()
                    finally:
                        os.close(terminal)
                        os.close(master)
                    assert {row['task_id'] for row in runtime.interactive_sessions()} == running_tasks
                    assert len(model_calls) == running_calls
                finally:
                    release.set()
                completed = wait('runtime-show', fork_id, status='completed')
                assert completed['skill_version'] == selected['skill_version']
                assert completed['permission']['state'] == 'declared'
                continued = cli('runtime-chat', '--continue', cwd=worktree, input_text='/exit\n')
                assert continued.returncode == 0, continued.stderr
                assert '你 > 核对运行中的后台会话' in continued.stdout
                retry_task = runtime.create_task('旧执行轮次恢复夹具', mode='interactive')
                original_attempt = runtime.create_session(retry_task)
                runtime.append_message(original_attempt, Message('user', '旧执行轮次问题'))
                runtime.complete_reply(retry_task, original_attempt, '旧执行轮次回答', turn_detail={})
                runtime.create_attempt(retry_task)
                latest_attempt = runtime.create_session(retry_task)
                runtime.finish(retry_task, latest_attempt, 'interrupted')
                before_branch = runtime.interactive_sessions()
                before_model = len(model_calls)
                unready = cli('runtime-chat', '--resume', str(latest_attempt), cwd=worktree,
                              input_text='/branch\n/fork\n/fork 旧轮次不可用于派发\n/exit\n')
                assert unready.returncode == 0, unready.stderr
                assert unready.stdout.count('指定会话没有可用于分支的完整回复') == 3
                assert runtime.interactive_sessions() == before_branch
                assert len(model_calls) == before_model
                runtime.append_message(latest_attempt, Message('user', '当前执行轮次问题'))
                runtime.complete_reply(retry_task, latest_attempt, '当前执行轮次回答', turn_detail={})
                retry_calls = len(model_calls)
                old = cli('runtime-chat', '--resume', str(original_attempt), cwd=worktree,
                          input_text='旧执行轮次的普通输入应保持未提交\n/exit\n')
                assert old.returncode == 1, old.stdout + old.stderr
                assert '旧执行轮次回答' in old.stdout
                assert '当前执行轮次回答' not in old.stdout
                assert f'/resume {latest_attempt}' in old.stdout
                current = cli('runtime-chat', '--resume', str(latest_attempt), cwd=worktree, input_text='/exit\n')
                assert current.returncode == 0, current.stderr
                assert '当前执行轮次回答' in current.stdout
                assert len(model_calls) == retry_calls
                old_branch = cli('runtime-chat', '--resume', str(original_attempt), '--fork-session', cwd=worktree,
                                 input_text='继续旧执行轮次的分支\n/exit\n')
                assert old_branch.returncode == 0, old_branch.stdout + old_branch.stderr
                match = re.search(r'已打开分支会话 #(\d+)，原会话 #(\d+)', old_branch.stdout)
                assert match and int(match[2]) == original_attempt
                old_branch_id = int(match[1])
                assert [message.content for message in runtime.messages(old_branch_id)][:3] == [
                    '旧执行轮次问题', '旧执行轮次回答', '继续旧执行轮次的分支',
                ]
                assert [message.content for message in runtime.messages(latest_attempt)] == [
                    '当前执行轮次问题', '当前执行轮次回答',
                ]
                branch_call, = model_calls[retry_calls:]
                assert '旧执行轮次回答' in branch_call
                assert '继续旧执行轮次的分支' in branch_call
                assert '当前执行轮次回答' not in branch_call
                before_idle = len(model_calls)
                idle_copy = cli('runtime-chat', '--resume', str(latest_attempt), cwd=worktree,
                                input_text='/fork\n/status\n/exit\n')
                assert idle_copy.returncode == 0, idle_copy.stderr
                copy_task = int(re.search(r'后台分支 #(\d+) 等待首次指令', idle_copy.stdout)[1])
                assert f'任务#{retry_task}' in idle_copy.stdout.split('等待首次指令', 1)[1]
                assert runtime.interactive_transcript(copy_task) == runtime.interactive_transcript(retry_task)
                assert len(model_calls) == before_idle
                before_startup_fork = len(model_calls)
                before_lookup = runtime.interactive_sessions()
                missing_history = fault_gate.with_name('missing-session-history')
                missing_history.write_text(str(completed['session_id']))
                empty_project = tmp_path / 'empty-fork-project'
                empty_project.mkdir()
                empty_fork = cli('runtime-chat', '--continue', '--fork-session', cwd=empty_project,
                                 input_text='没有分支起点时这条输入应保持未提交\n/exit\n')
                assert empty_fork.returncode == 1, empty_fork.stdout + empty_fork.stderr
                assert '暂无可恢复的交互会话' in empty_fork.stdout
                assert runtime.interactive_sessions() == before_lookup
                assert len(model_calls) == before_startup_fork
                missing_latest = cli('runtime-chat', '--continue', cwd=worktree,
                                     input_text='最近会话消失时输入应保持未提交\n/exit\n')
                assert missing_latest.returncode == 1, missing_latest.stdout + missing_latest.stderr
                assert '未找到该交互会话' in missing_latest.stdout
                assert not missing_history.exists()
                assert runtime.interactive_sessions() == before_lookup
                assert len(model_calls) == before_startup_fork
                for flags, original in ((['--continue'], completed),
                                        (['--resume', str(session['session_id'])], selected | {'session_id': session['session_id']})):
                    original_history = runtime.interactive_transcript(original['id'])
                    branched = cli('runtime-chat', *flags, '--fork-session', cwd=worktree, input_text='/exit\n')
                    assert branched.returncode == 0, branched.stderr
                    match = re.search(r'已打开分支会话 #(\d+)，原会话 #(\d+)', branched.stdout)
                    assert match and int(match[2]) == original['session_id']
                    new_task = runtime.session(int(match[1]))['task_id']
                    assert new_task != original['id']
                    assert runtime.interactive_transcript(new_task) == original_history
                    assert runtime.interactive_transcript(original['id']) == original_history
                    assert runtime.permission(new_task)['state'] == 'declared'
                assert len(model_calls) == before_startup_fork
                lookup_failure = fault_gate.with_name('fail-fork-readback')
                lookup_failure.write_text(str(session['session_id']))
                before_lookup = runtime.interactive_sessions()
                failed_resume = cli('runtime-chat', '--resume', str(session['session_id']), cwd=worktree,
                                    input_text='恢复失败时不应提交此输入\n/exit\n')
                assert failed_resume.returncode == 1, failed_resume.stdout + failed_resume.stderr
                assert '暂时无法查询会话，请重试原启动命令。' in failed_resume.stdout
                assert not lookup_failure.exists()
                assert runtime.interactive_sessions() == before_lookup
                assert len(model_calls) == before_startup_fork
                missing_history.write_text(str(completed['session_id']))
                failed_selection = cli('runtime-chat', '--resume', cwd=worktree,
                                       input_text=f"{completed['session_id']}\n选中会话打开失败时此输入应保持未提交\n/exit\n")
                assert failed_selection.returncode == 1, failed_selection.stdout + failed_selection.stderr
                assert '未找到该交互会话' in failed_selection.stdout
                assert not missing_history.exists()
                for invalid_target in ('9' * 20, '长' * 201, '   '):
                    invalid = cli('runtime-chat', '--resume', invalid_target, cwd=worktree,
                                  input_text='恢复参数无效时此输入应保持未提交\n/exit\n')
                    assert invalid.returncode == 1, invalid.stdout + invalid.stderr
                assert runtime.interactive_sessions() == before_lookup
                assert len(model_calls) == before_startup_fork
                missing_id = cli('runtime-chat', '--resume', '9223372036854775807', cwd=worktree,
                                 input_text='如果错误进入空白聊天将会提交此提示\n/exit\n')
                assert missing_id.returncode == 1, missing_id.stdout + missing_id.stderr
                assert '未找到该交互会话' in missing_id.stdout
                missing_name = cli('runtime-chat', '--resume', '不存在的工作树会话', cwd=worktree,
                                   input_text='\n/exit\n')
                assert missing_name.returncode == 0, missing_name.stdout + missing_name.stderr
                assert '搜索会话：不存在的工作树会话' in missing_name.stdout
                assert '没有匹配的会话' in missing_name.stdout
                assert len(model_calls) == before_startup_fork
                assert all(row['title'] != '如果错误进入空白聊天将会提交此提示' for row in runtime.interactive_sessions())
                fault_gate.with_name('fail-fork-readback').touch()
                before_tasks = {row['task_id'] for row in runtime.interactive_sessions()}
                pending = cli('runtime-chat', '--resume', str(session['session_id']), '--fork-session',
                              cwd=worktree, input_text='分支回读失败时这条输入应保持未提交\n/exit\n')
                assert pending.returncode == 1, pending.stdout + pending.stderr
                recovered_id = re.search(r'已创建分支会话 #(\d+)，请用 /resume \1 打开', pending.stdout)[1]
                assert '已打开分支会话' not in pending.stdout
                recovered_task = runtime.session(int(recovered_id))['task_id']
                assert {row['task_id'] for row in runtime.interactive_sessions()} - before_tasks == {recovered_task}
                recovered = cli('runtime-chat', '--resume', recovered_id, cwd=worktree, input_text='/exit\n')
                assert recovered.returncode == 0, recovered.stderr
                assert '你 > 核对关联检出' in recovered.stdout
                assert len(model_calls) == before_startup_fork

                paged_source = tmp_path / 'branch-reader'
                paged_source.mkdir()
                (paged_source / 'SKILL.md').write_text(
                    '会话 ${CLAUDE_SESSION_ID}\n' + '中🙂' * 5200 + '末页 ${CLAUDE_SESSION_ID}', encoding='utf-8',
                )
                page_version = wait('install-skill', str(paged_source))['version']
                page_project = '合成分支续页'
                wait('enable-installed-skill', page_project, page_version)
                original = wait('runtime-submit', '运行工具用例 分页首页用例', '--project-key', page_project)
                wait('runtime-show', str(original['task_id']), status='completed')
                chat = cli('runtime-chat', str(original['task_id']), '--project-key', page_project,
                           input_text='/branch 分页核对\n运行工具用例 分页分支用例\n/exit\n')
                assert chat.returncode == 0, chat.stderr
                branch = runtime.interactive_sessions()[0]
                assert branch['session_id'] != original['session_id'] and branch['status'] == 'completed'
                first_page, next_page = (json.loads(item.content) for item in runtime.messages(branch['session_id'])
                                         if item.role == 'tool' and item.name == 'skill')
                assert next_page['status'] == 'ok'
                assert next_page['skill']['invocation_digest'] == first_page['skill']['invocation_digest']
                assert next_page['summary'].endswith(f"末页 {original['session_id']}")
                summary_calls = len(model_calls)
                compacted = cli('runtime-chat', str(branch['task_id']), '--project-key', page_project,
                                input_text='/compact 保留核对标识\n/exit\n')
                assert compacted.returncode == 0 and '压缩工具结果' in compacted.stdout, compacted.stdout
                assert len(model_calls) == summary_calls + 1
                view, _ = runtime.model_messages(branch['session_id'])
                retained, = (json.loads(item.content) for item in view if item.role == 'tool' and item.name == 'skill')
                assert retained['skill']['invocation_digest'] == first_page['skill']['invocation_digest']
                assert retained['skill']['offset'] == 0 and 'Skill 正文已裁剪' in retained['summary']
                assert f"末页 {original['session_id']}" not in retained['summary']
                assert any(item.role == 'tool' and item.name == 'skill' and json.loads(item.content) == next_page
                           for item in runtime.messages(branch['session_id']))
            finally:
                release.set()
                if service.poll() is None:
                    service.terminate()
                    service.wait(timeout=8)
                model.shutdown()


@pytest.mark.parametrize('scenario', ['stream', 'tool_batch', 'interrupt'])
def test_pi_steering_in_the_same_running_session(tmp_path, scenario):
    contacted, release = Event(), Event()
    requests = []
    material = tmp_path / 'sample.txt'
    material.write_text('读取结果标记')

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append(request['messages'])
            if len(requests) == 1:
                contacted.set()
                if not release.wait(10):
                    self.send_error(504)
                    return
            chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0, 'model': 'fixture',
                     'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': f'回复 {len(requests)}'},
                                  'finish_reason': 'stop'}],
                     'usage': {'prompt_tokens': 17, 'completion_tokens': 8, 'total_tokens': 25}}
            if scenario == 'tool_batch' and len(requests) == 1:
                chunk['choices'][0].update(delta={'role': 'assistant', 'tool_calls': [
                    {'index': 0, 'id': 'call_read', 'type': 'function', 'function': {
                        'name': 'read', 'arguments': json.dumps({'path': str(material)})}},
                ]}, finish_reason='tool_calls')
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            self.wfile.write(f'data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n'.encode())

    async def run(runtime):
        runner = PiRunner(tmp_path, 'fixture', 'fixture', None, session_cwd=tmp_path)
        service = RuntimeService(runtime, lambda: PiModelAdapter(runner, reuse_session=True),
                                 policy_factory=lambda: PolicyReview(allowed_roots=(tmp_path,)),
                                 permission_factory=lambda: PermissionBroker(
                                     'authorized', frozenset({'document.read'}),
                                     datetime.now(timezone.utc) + timedelta(minutes=1), frozenset({str(material)})))
        inbox = tmp_path / 'inbox'
        inbox.mkdir()
        app = create_app(tmp_path, inbox, 'local-test-token', runtime_service=service)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver',
                                         headers={'Authorization': 'Bearer local-test-token'}) as client:
                handle = await service.submit('请完成原任务', mode='interactive')
                assert await asyncio.to_thread(contacted.wait, 8)
                route = f'/runtime/tasks/{handle.task_id}'
                async with asyncio.timeout(5):
                    while not (await client.get(route)).raise_for_status().json().get('steering_ready'):
                        await asyncio.sleep(0.01)
                steer_id = 'a' * 32
                second_steer_id = 'b' * 32
                payload = {'id': steer_id, 'prompt': '最后只给我结论'}
                second_payload = {'id': second_steer_id, 'prompt': '补充第二条要求'}
                assert (await client.post(f'{route}/steer', json=payload | {'prompt': '/help'})).status_code == 422
                assert (await client.post(f'{route}/steer', json=payload)).raise_for_status().json() == {'queued': True}
                assert (await client.post(f'{route}/steer', json=second_payload)).raise_for_status().json() == {'queued': True}
                # Keep the first provider reply open while Pi receives both queued inputs.
                await asyncio.sleep(0.1)
                assert len(requests) == 1
                if scenario == 'interrupt':
                    stopped = (await client.post(f'{route}/interrupt', params={'steer_id': steer_id})).raise_for_status().json()
                    assert stopped['status'] == 'interrupted'
                    assert stopped['steering_applied'] is False
                    assert [m['content'] for m in runtime.interactive_transcript(handle.task_id)
                            if m['role'] == 'user'] == ['请完成原任务']
                    assert len(requests) == 1
                    second_status = (await client.get(route, params={'steer_id': second_steer_id})).raise_for_status().json()
                    assert second_status['steering_applied'] is False
                    return
                release.set()
                result = await asyncio.wait_for(service.wait(handle.task_id), 10)
                assert result.status == 'completed'
                assert len(requests) == 2
                assert requests[1][-1]['role'] == 'user'
                if scenario == 'tool_batch':
                    assert any(m['role'] == 'tool' and '读取结果标记' in json.dumps(m, ensure_ascii=False)
                               for m in requests[1][:-1])
                assert '最后只给我结论' in json.dumps(requests[1], ensure_ascii=False)
                assert '补充第二条要求' in json.dumps(requests[1], ensure_ascii=False)
                status = (await client.get(route, params={'steer_id': steer_id})).raise_for_status().json()
                second_status = (await client.get(route, params={'steer_id': second_steer_id})).raise_for_status().json()
                assert status['steering_applied'] is True
                assert second_status['steering_applied'] is True
                transcript = runtime.interactive_transcript(handle.task_id)
                assert [m['content'] for m in transcript if m['role'] == 'user'] == [
                    '请完成原任务', '最后只给我结论', '补充第二条要求']
                assert transcript[-1]['content'] == '回复 2'
        finally:
            release.set()
            await service.shutdown()

    with ThreadingHTTPServer(('127.0.0.1', 0), Model) as model:
        Thread(target=model.serve_forever, daemon=True).start()
        (tmp_path / 'pi').mkdir()
        (tmp_path / 'pi/models.json').write_text(json.dumps({'providers': {'fixture': {
            'api': 'openai-completions', 'baseUrl': f'http://127.0.0.1:{model.server_port}/v1',
            'apiKey': 'fixture', 'models': [{'id': 'fixture', 'contextWindow': 32000, 'maxTokens': 1024}],
        }}}))
        store = Store(tmp_path / 'db.sqlite')
        try:
            asyncio.run(run(RuntimeStore(store)))
        finally:
            model.shutdown()
