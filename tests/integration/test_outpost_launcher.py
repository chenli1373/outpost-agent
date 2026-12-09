import os
from pathlib import Path
import pty
import select
import signal
import socket
import subprocess
import sys
import termios
from time import monotonic, sleep

import pytest


@pytest.mark.parametrize(('exit_keys', 'chat_args'), [
    (b'/exit\n', []), (b'\x03', []), (None, []), (b'/exit\n', ['--continue']),
])
def test_outpost_terminal_exit_releases_service(tmp_path, exit_keys, chat_args):
    project = tmp_path / 'project'
    project.mkdir()
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
    source = Path(__file__).resolve().parents[2] / 'src'
    env = {k: v for k, v in os.environ.items() if not k.endswith('_API_KEY')}
    env.update(PYTHONPATH=str(source), DEEPSEEK_API_KEY='local-fixture',
               DEEPSEEK_BASE_URL='http://127.0.0.1:1', DEEPSEEK_MODEL='deepseek-flash',
               PERSONAL_AI_DEFAULT_MODEL='deepseek')
    args = [sys.executable, '-P', '-c',
            'from pathlib import Path; import sys; '
            'from personal_ai.interfaces.cli import launcher; '
            'launcher.PORT = int(sys.argv[2]); launcher.main(Path(sys.argv[1]), sys.argv[3:])',
            str(tmp_path), str(port), *chat_args]
    pid, terminal = pty.fork()
    if pid == 0:
        os.chdir(project)
        os.execve(args[0], args, env)
    try:
        output = b''
        deadline = monotonic() + 10
        while '你 >'.encode() not in output:
            remaining = deadline - monotonic()
            assert remaining > 0 and select.select([terminal], [], [], remaining)[0], output
            output += os.read(terminal, 4096)
        assert ('暂无可恢复的交互会话。'.encode() in output) == bool(chat_args)
        contender = subprocess.run(args, cwd=project, env=env, capture_output=True, timeout=5)
        assert contender.returncode != 0 and '无法绑定本地端口'.encode() in contender.stderr
        with socket.create_connection(('127.0.0.1', port), timeout=1):
            assert (tmp_path / '.personal-ai' / 'tickets.sqlite3').is_file()
        if exit_keys is None:
            os.kill(pid, signal.SIGKILL)
        else:
            os.write(terminal, exit_keys)
        while monotonic() < deadline:
            exited, status = os.waitpid(pid, os.WNOHANG)
            if exited:
                pid = None
                assert os.waitstatus_to_exitcode(status) == (-signal.SIGKILL if exit_keys is None else 0)
                break
            select.select([], [], [], 0.05)
        assert pid is None, '退出操作未关闭启动器'
        while True:
            with socket.socket() as probe:
                if probe.connect_ex(('127.0.0.1', port)) != 0:
                    break
            assert monotonic() < deadline, '退出后服务仍在监听'
            select.select([], [], [], 0.05)
    finally:
        os.close(terminal)
        if pid is not None:
            os.kill(pid, signal.SIGTERM)
            os.waitpid(pid, 0)


def test_outpost_dev_caps_provider_requests_and_isolates_exports(tmp_path):
    import json
    import shutil
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    received = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            received.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0,
                     'model': received[-1]['model'], 'choices': [{'index': 0, 'finish_reason': 'stop',
                     'delta': {'role': 'assistant', 'content': 'fixture-model-result'}}]}
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            self.wfile.write(f'data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n'.encode())

    with ThreadingHTTPServer(('127.0.0.1', 0), Provider) as provider:
        Thread(target=provider.serve_forever, daemon=True).start()
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            daily_port = probe.getsockname()[1]
        daily = tmp_path / 'daily'
        daily.mkdir()
        persona_document = json.dumps({'profile': {'name': '日常版文件人格'}, 'reason': '测试直接读取'})
        (daily / 'persona.json').write_text(persona_document, encoding='utf-8')
        (tmp_path / 'persona.json').write_text(persona_document, encoding='utf-8')
        repo = Path(__file__).resolve().parents[2]
        shutil.copy2(repo / 'outpost.sh', tmp_path)
        for name in ('src', 'node_modules'):
            (tmp_path / name).symlink_to(repo / name, target_is_directory=True)
        (tmp_path / '.venv').symlink_to(Path(sys.prefix), target_is_directory=True)
        (tmp_path / '.env').write_text(
            f'DEEPSEEK_API_KEY=fixture\nDEEPSEEK_BASE_URL=http://127.0.0.1:{provider.server_port}/v1\n'
            'DEEPSEEK_MODEL=legacy-env-model\nPERSONAL_AI_DEFAULT_MODEL=deepseek\n')
        (tmp_path / 'models.json').write_text(json.dumps({'default': 'deepseek', 'models': {'deepseek': {
            'endpoint': 'deepseek', 'base_url': f'http://127.0.0.1:{provider.server_port}/v1',
            'protocol': 'openai-completions', 'credential_env': 'DEEPSEEK_API_KEY',
            'model': 'deepseek-flash', 'context_window': 32000, 'max_output_tokens': 1024,
        }}}))
        env = {k: v for k, v in os.environ.items() if not (k.endswith('_API_KEY') or k.startswith('PERSONAL_AI_'))}
        env.update(UV_CACHE_DIR=str(tmp_path / 'uv-cache'), PYTHONUNBUFFERED='1')
        daily_env = dict(env, PYTHONPATH=str(repo / 'src'), DEEPSEEK_API_KEY='fixture',
                         DEEPSEEK_BASE_URL=f'http://127.0.0.1:{provider.server_port}/v1',
                         DEEPSEEK_MODEL='deepseek-flash', DEEPSEEK_MODEL_2='deepseek-alternate',
                         PERSONAL_AI_DEFAULT_MODEL='deepseek')
        daily_command = [sys.executable, '-P', '-c',
                         'from pathlib import Path; import sys; '
                         'from personal_ai.interfaces.cli import launcher; '
                         'launcher.PORT = int(sys.argv[2]); launcher.main(Path(sys.argv[1]))',
                         str(daily), str(daily_port)]
        service = subprocess.Popen(daily_command, cwd=daily, env=daily_env, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            deadline = monotonic() + 10
            while not (daily / '.personal-ai/tickets.sqlite3').exists():
                assert service.poll() is None and monotonic() < deadline, '日常实例未就绪'
                sleep(0.05)
            result = subprocess.run([tmp_path / 'outpost.sh', '--max-model-calls', '1'], cwd=tmp_path,
                                    env=dict(env, OUTPOST_LAUNCH_MODE='dev'),
                                    input='请回复测试结果\n/export 1\n第二次请求应被拦截\n/exit\n', text=True,
                                    capture_output=True, timeout=40)
            assert service.poll() is None
            daily_output, _ = service.communicate('/model\n2\n介绍一下你自己\n/exit\n', timeout=15)
            assert service.returncode == 0 and 'fixture-model-result' in daily_output, daily_output
            assert '下一轮使用 deepseek-2。' in daily_output
            assert '日常版文件人格 > fixture-model-result' in daily_output
        finally:
            if service.poll() is None:
                service.terminate()
                service.communicate(timeout=25)
            provider.shutdown()
        log = result.stdout + result.stderr
        assert result.returncode == 0, log
        (run,) = (tmp_path / '.acceptance/dev-runtime').iterdir()
        runtime = json.loads((run / 'runtime.json').read_text())
        assert runtime['port'] != daily_port
        assert runtime['model_call_limit'] == 1 and not runtime['desktop_notifications']
        assert len(received) == 2, log
        assert '请回复测试结果' in str(received[0])
        assert '介绍一下你自己' in str(received[1])
        assert [request['model'] for request in received] == ['deepseek-flash', 'deepseek-alternate']
        assert '日常版文件人格' not in str(received[0])
        assert '日常版文件人格' in str(received[1])
        assert (daily / 'persona.json').read_text(encoding='utf-8') == persona_document
        assert (daily / '.personal-ai/api.token').read_text() != (run / 'state/api.token').read_text()
        assert 'fixture-model-result' in log, log
        assert '模型请求额度已用完' in log, log
        assert (run / 'state/tickets.sqlite3').is_file()
        assert not (tmp_path / '.personal-ai').exists()
        (export,) = (run / 'outputs/runtime').iterdir()
        assert export.read_text() == 'fixture-model-result'
        with socket.socket() as probe:
            assert probe.connect_ex(('127.0.0.1', runtime['port'])) != 0


def test_outpost_dev_renders_streaming_markdown_in_terminal(tmp_path):
    import json
    import shutil
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Event, Thread

    finish = Event()
    first_text = '## 验收标题\n\n- **项目**\n\n无换行的流式预览'
    last_text = '\n\n```python\nprint(42)\n```\n\n最终正文'

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            for text, reason in ((first_text, None), (last_text, 'stop')):
                chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0,
                         'model': 'deepseek-flash', 'choices': [{'index': 0, 'finish_reason': reason,
                         'delta': {'role': 'assistant', 'content': text}}]}
                self.wfile.write(f'data: {json.dumps(chunk)}\n\n'.encode())
                self.wfile.flush()
                if reason is None:
                    finish.wait(12)
            self.wfile.write(b'data: [DONE]\n\n')

    with ThreadingHTTPServer(('127.0.0.1', 0), Provider) as provider:
        thread = Thread(target=provider.serve_forever, daemon=True)
        thread.start()
        repo = Path(__file__).resolve().parents[2]
        launcher = 'outpost-dev.sh' if (repo / 'outpost-dev.sh').is_file() else 'outpost.sh'
        shutil.copy2(repo / 'outpost.sh', tmp_path)
        if launcher != 'outpost.sh':
            shutil.copy2(repo / launcher, tmp_path)
        for name in ('src', 'node_modules'):
            (tmp_path / name).symlink_to(repo / name, target_is_directory=True)
        (tmp_path / '.venv').symlink_to(Path(sys.prefix), target_is_directory=True)
        (tmp_path / '.env').write_text(
            f'DEEPSEEK_API_KEY=fixture\nDEEPSEEK_BASE_URL=http://127.0.0.1:{provider.server_port}/v1\n'
            'DEEPSEEK_MODEL=deepseek-flash\nPERSONAL_AI_DEFAULT_MODEL=deepseek\n')
        env = {k: v for k, v in os.environ.items() if not (k.endswith('_API_KEY') or k.startswith('PERSONAL_AI_'))}
        env.pop('NO_COLOR', None)
        env.update(UV_CACHE_DIR=str(tmp_path / 'uv-cache'), TERM='xterm-256color',
                   COLORTERM='truecolor', OUTPOST_LAUNCH_MODE='dev')
        master, terminal = pty.openpty()
        termios.tcsetwinsize(terminal, (24, 80))
        original_terminal = termios.tcgetattr(terminal)
        output = bytearray()

        def read_until(text):
            deadline = monotonic() + 10
            while text.encode() not in output:
                remaining = deadline - monotonic()
                assert remaining > 0 and select.select([master], [], [], remaining)[0], output.decode(errors='replace')
                output.extend(os.read(master, 8192))

        try:
            with subprocess.Popen([tmp_path / launcher, '--max-model-calls', '1'],
                                  cwd=tmp_path, env=env, stdin=terminal, stdout=terminal, stderr=terminal) as chat:
                try:
                    read_until('\x1b]11;?\x1b\\')
                    os.write(master, b'\x1b]11;rgb:3000/0a00/2400\x1b\\')
                    read_until('你 > ')
                    os.write(master, '检查 Markdown 样式\r'.encode())
                    read_until('无换行的流式预览')
                    read_until('待发送 > ')
                    assert '你 > 检查 Markdown 样式'.encode() in output
                    assert '验收标题'.encode() in output and '项目'.encode() in output
                    assert b'48;2;73;39;62m' in output  # Composer shade, 12% white.
                    assert b'48;2;81;49;71m' in output  # Submitted prompt shade, 16% white.
                    assert b'38;2;250;179;135m' in output  # Mocha heading.
                    assert b'38;2;235;160;172m' in output  # Mocha strong text.
                    # Text follows the saved transcript cursor directly, before any bottom-row positioning.
                    before_text = output[:output.index('无换行的流式预览'.encode())]
                    assert b'\x1b[24;' not in before_text.rsplit(b'\x1b7', 1)[-1]
                    assert b'\x1b[2K' not in before_text.rsplit(b'\x1b7', 1)[-1]
                    assert b'## ' not in output and b'**' not in output
                    finish.set()
                    read_until('最终正文')
                    read_until('已完成')
                    assert b'42' in output and b'```' not in output
                    assert output.count('最终正文'.encode()) == 1
                    assert '余额'.encode() not in output
                    os.write(master, b'/exit\r')
                    assert chat.wait(timeout=10) == 0
                    assert termios.tcgetattr(terminal) == original_terminal
                finally:
                    finish.set()
                    if chat.poll() is None:
                        chat.terminate()
        finally:
            os.close(terminal)
            os.close(master)
            provider.shutdown()
            thread.join()
