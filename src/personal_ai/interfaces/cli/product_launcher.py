"""正式产品启动器。开发验收入口不属于正式产品启动链。"""

import argparse
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
from time import monotonic, sleep
from secrets import token_hex
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from ...__main__ import main as cli_main
from ...config import settings
from .desktop_lifecycle import cleanup_previous_runtime, cleanup_previous_window, remove_window_record, write_window_record

PORT = 8765

def wait_for_runtime(service, state, port):
    fetch = build_opener(ProxyHandler({})).open
    deadline = monotonic() + 20
    while monotonic() < deadline and service.poll() is None:
        try:
            token = (state / 'api.token').read_text()
            request = Request(f'http://127.0.0.1:{port}/runtime/doctor',
                              headers={'Authorization': f'Bearer {token}'})
            with fetch(request, timeout=0.5) as response:
                if not json.load(response)['confirmed']['runtime_enabled']:
                    sys.exit('Runtime 未启用。请检查安装目录中的 .env 和默认模型。')
                return
        except HTTPError as error:
            error.close()
            raise SystemExit(f'本地 Runtime 检查失败（HTTP {error.code}）。') from error
        except (FileNotFoundError, URLError, TimeoutError, ConnectionError):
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

def main(root, argv=()):
    parser = argparse.ArgumentParser(prog='outpost', allow_abbrev=False, description='启动正式 Outpost 对话和本地服务')
    parser.add_argument('--continue', dest='continue_latest', action='store_true', help='续接当前项目最近的会话')
    parser.add_argument('--desktop', action='store_true', help='启动 Outpost 桌面应用')
    args = parser.parse_args(argv)
    launch_directory = Path.cwd()
    chat_options = ['--workspace-chat', '--workspace-launch-directory', str(launch_directory)]
    if args.continue_latest:
        chat_options.append('--continue')
    deployment = settings()
    # 正式产品只使用用户数据目录；绝不读取源码目录或开发验收目录中的状态。
    state = deployment.path(deployment.state_dir, root).resolve()
    source_root = root.resolve()
    if state == source_root or state.is_relative_to(source_root):
        raise SystemExit('正式产品状态目录不能位于源码目录，请设置 OUTPOST_STATE_DIR 到独立的用户数据目录。')
    data_root = state.parent
    inbox = deployment.path(deployment.inbox_dir, data_root)
    output_root = (deployment.path(deployment.output_dir, data_root)
                   if deployment.output_dir else Path.home() / 'personal-ai-data' / '产物')
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    inbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    output_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    cleanup_previous_runtime(state, source_root)
    identity = None
    if args.desktop:
        # Never reuse a hidden/old desktop instance. Only the exact product
        # state and source root recorded by the previous launcher are eligible
        # for cleanup; unrelated GTK windows are untouched.
        cleanup_previous_window(state, source_root)
        identity = f"org.outpost.desktop.p{os.getpid()}.x{token_hex(4)}"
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
            port = listener.getsockname()[1]
            options = ['--state', str(state), '--port', str(port)]
            service_flags = ['--persona-file', str(root / 'persona.json')]
            if args.desktop:
                service_flags.extend(('--desktop-ui-url-file', str(state / 'desktop-url')))
            model_config = root / 'models.json'
            if model_config.exists() or model_config.is_symlink():
                service_flags.extend(('--model-config', str(model_config)))
            fd = listener.fileno()
            service = subprocess.Popen(
                [sys.executable, '-P', '-m', 'personal_ai', *options, 'serve',
                 '--work-rules-root', str(root), '--launch-directory', str(launch_directory),
                 '--inbox', str(inbox), *service_flags, '--launcher-fds', str(fd), str(lifetime_read)],
                cwd=root, stdin=subprocess.DEVNULL, start_new_session=True, pass_fds=(fd, lifetime_read),
            )
        wait_for_runtime(service, state, port)
        if args.desktop:
            from .desktop_bridge import desktop_server
            server, url = desktop_server(root / 'frontend' / 'workbench', state, port, mode='product', desktop=True,
                                         workspace_roots={'project': launch_directory, 'artifacts': output_root,
                                                         'inbox': inbox})
            desktop_url_file = state / 'desktop-url'
            desktop_url_file.write_text(identity, encoding='utf-8')
            try:
                host = Path(__file__).resolve().with_name('linux_window.py')
                icon = root / 'frontend' / 'workbench' / 'outpost.svg'
                with subprocess.Popen(['/usr/bin/python3', '-I', str(host), identity, str(state), str(icon)],
                                      stdin=subprocess.PIPE, start_new_session=True) as window:
                    write_window_record(state, source_root, identity, os.getpid(), window.pid)
                    try:
                        window.stdin.write((url + '\n').encode())
                        window.stdin.flush()
                        print('关闭窗口后继续后台工作。再次启动会清理旧窗口并加载当前代码，Ctrl+Q 完全退出。', flush=True)
                        if window.wait():
                            sys.exit('桌面窗口启动失败，请检查 GTK 3 和 WebKitGTK 4.0。')
                    finally:
                        remove_window_record(state, os.getpid(), window.pid)
            finally:
                server.shutdown()
                server.server_close()
                desktop_url_file.unlink(missing_ok=True)
            return
        cli_main([*options, 'runtime-chat', *chat_options])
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
    main(Path(sys.argv[1]), sys.argv[2:])
