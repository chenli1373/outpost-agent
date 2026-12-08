import os
from pathlib import Path
import pty
import select
import signal
import socket
import subprocess
import sys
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
                     'model': 'deepseek-flash', 'choices': [{'index': 0, 'finish_reason': 'stop',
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
        repo = Path(__file__).resolve().parents[2]
        shutil.copy2(repo / 'outpost.sh', tmp_path)
        for name in ('src', 'node_modules'):
            (tmp_path / name).symlink_to(repo / name, target_is_directory=True)
        (tmp_path / '.venv').symlink_to(Path(sys.prefix), target_is_directory=True)
        (tmp_path / '.env').write_text(
            f'DEEPSEEK_API_KEY=fixture\nDEEPSEEK_BASE_URL=http://127.0.0.1:{provider.server_port}/v1\n'
            'DEEPSEEK_MODEL=deepseek-flash\nPERSONAL_AI_DEFAULT_MODEL=deepseek\n')
        env = {k: v for k, v in os.environ.items() if not (k.endswith('_API_KEY') or k.startswith('PERSONAL_AI_'))}
        env.update(UV_CACHE_DIR=str(tmp_path / 'uv-cache'), PYTHONUNBUFFERED='1')
        daily_env = dict(env, PYTHONPATH=str(repo / 'src'), DEEPSEEK_API_KEY='fixture',
                         DEEPSEEK_BASE_URL=f'http://127.0.0.1:{provider.server_port}/v1',
                         DEEPSEEK_MODEL='deepseek-flash', PERSONAL_AI_DEFAULT_MODEL='deepseek')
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
            daily_output, _ = service.communicate('请回复日常实例测试\n/exit\n', timeout=15)
            assert service.returncode == 0 and 'fixture-model-result' in daily_output, daily_output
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
        assert '请回复日常实例测试' in str(received[1])
        assert (daily / '.personal-ai/api.token').read_text() != (run / 'state/api.token').read_text()
        assert 'fixture-model-result' in log, log
        assert '模型请求额度已用完' in log, log
        assert (run / 'state/tickets.sqlite3').is_file()
        assert not (tmp_path / '.personal-ai').exists()
        (export,) = (run / 'outputs/runtime').iterdir()
        assert export.read_text() == 'fixture-model-result'
        with socket.socket() as probe:
            assert probe.connect_ex(('127.0.0.1', runtime['port'])) != 0
