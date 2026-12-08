import os
from pathlib import Path
import pty
import select
import signal
import socket
import subprocess
import sys
from time import monotonic

import pytest


@pytest.mark.parametrize('exit_keys', [b'/exit\n', b'\x03', None])
def test_outpost_terminal_exit_releases_service(tmp_path, exit_keys):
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
            'launcher.PORT = int(sys.argv[2]); launcher.main(Path(sys.argv[1]))',
            str(tmp_path), str(port)]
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
