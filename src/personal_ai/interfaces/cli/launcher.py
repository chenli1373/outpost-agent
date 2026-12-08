"""Run one terminal session with its own local service lifetime."""

import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from ...__main__ import main as cli_main


PORT = 8765


def wait_for_runtime(service, state):
    fetch = build_opener(ProxyHandler({})).open
    deadline = monotonic() + 20
    while monotonic() < deadline and service.poll() is None:
        try:
            token = (state / 'api.token').read_text()
            request = Request(f'http://127.0.0.1:{PORT}/runtime/doctor',
                              headers={'Authorization': f'Bearer {token}'})
            with fetch(request, timeout=0.5) as response:
                if not json.load(response)['confirmed']['runtime_enabled']:
                    sys.exit('Runtime 未启用。请检查安装目录中的 .env 和默认模型。')
                return
        except HTTPError as error:
            error.close()
            raise SystemExit(f'本地 Runtime 检查失败（HTTP {error.code}）。') from error
        except (FileNotFoundError, URLError, TimeoutError):
            sleep(0.1)
    sys.exit('Outpost 服务未能就绪。请检查上面的服务启动信息。')


def stop_service(service):
    if service.poll() is None:
        service.terminate()
    try:
        service.wait(timeout=20)
    except subprocess.TimeoutExpired:
        service.kill()
        service.wait()
        print('本地服务关闭超时，进程已终止。', file=sys.stderr)


def main(root):
    state = root / '.personal-ai'
    inbox = root / 'inbox'
    inbox.mkdir(exist_ok=True)
    options = ['--state', str(state), '--port', str(PORT)]
    service = None
    lifetime_read, lifetime_write = os.pipe()

    def interrupt(_signum, _frame):
        raise KeyboardInterrupt

    for signum in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(signum, interrupt)
    try:
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                listener.bind(('127.0.0.1', PORT))
                listener.listen()
            except OSError as error:
                sys.exit(f'无法绑定本地端口 {PORT}（{error.strerror}）。')
            fd = listener.fileno()
            service = subprocess.Popen(
                [sys.executable, '-P', '-m', 'personal_ai', *options, 'serve',
                 '--inbox', str(inbox), '--launcher-fds', str(fd), str(lifetime_read)],
                cwd=root, stdin=subprocess.DEVNULL, start_new_session=True, pass_fds=(fd, lifetime_read),
            )
        wait_for_runtime(service, state)
        cli_main([*options, 'runtime-chat'])
    except KeyboardInterrupt:
        print()
    finally:
        if service is not None:
            for signum in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
                signal.signal(signum, signal.SIG_IGN)
            stop_service(service)
        os.close(lifetime_read)
        os.close(lifetime_write)


if __name__ == '__main__':
    main(Path(sys.argv[1]))
