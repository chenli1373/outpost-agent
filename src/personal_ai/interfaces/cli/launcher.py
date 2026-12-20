"""Run one terminal session with its own local service lifetime."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
from tempfile import mkdtemp
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from ...__main__ import main as cli_main
from .terminal import print_terminal_block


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


def main(root, argv=(), *, development=False):
    parser = argparse.ArgumentParser(prog='outpost-dev' if development else 'outpost', allow_abbrev=False, description='启动 Outpost 对话和本地服务')
    parser.add_argument('--continue', dest='continue_latest', action='store_true', help='续接当前项目最近的会话')
    parser.add_argument('--desktop', action='store_true', help='启动 Outpost 桌面应用')
    if development:
        parser.add_argument('--max-model-calls', type=int, default=3, help='本轮模型请求上限，默认 3')
        parser.add_argument('--preview', action='store_true', help='在本机浏览器预览隔离的主会话')
        parser.add_argument('--desktop-notifications', action='store_true', help='本轮启用桌面通知')
        parser.add_argument('--skill-install-root', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.desktop:
        # The installed Linux app needs one stable identity so clicking its icon
        # wakes the existing window instead of creating a second application.
        if development:
            # Development windows must not silently reuse a stale WebKit page after
            # a frontend change. Keep the ID valid and include the current shell
            # fingerprint so the next launch creates the new workbench instance.
            desktop_shell = root / 'frontend' / 'prototypes' / 'index.html'
            fingerprint = hashlib.sha256(
                str(root.resolve()).encode() + desktop_shell.read_bytes()
            ).hexdigest()[:12]
            identity = 'org.outpost.development.app' + fingerprint
        else:
            identity = 'org.outpost.desktop'
        try:
            wake = subprocess.run(['gapplication', 'launch', identity], capture_output=True, timeout=4)
        except (OSError, subprocess.TimeoutExpired):
            sys.exit('无法连接 Linux 桌面会话，请检查图形环境和 gapplication。')
        if wake.returncode == 0:
            print('已唤醒 Outpost。')
            return
    launch_directory = Path.cwd()
    chat_options = ['--workspace-chat', '--workspace-launch-directory', str(launch_directory)]
    if args.continue_latest:
        chat_options.append('--continue')
    port = PORT
    run = None
    if development:
        if args.max_model_calls <= 0:
            parser.error('--max-model-calls 必须为正整数')
        base = root / '.acceptance' / 'dev-runtime'
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Development is isolated from the daily installation, but its own
        # acceptance state is intentionally stable across CLI restarts. This
        # keeps a real WeChat binding and conversation available after a UI
        # change while the daily app continues using root/.personal-ai.
        current = base / 'current'
        if not current.exists() and current.is_symlink():
            current.unlink()
        if not current.exists():
            previous = sorted(
                (path for path in base.glob('run-*') if path.is_dir()),
                key=lambda path: path.stat().st_mtime, reverse=True,
            )
            if previous:
                # Adopt the most recent pre-change acceptance run once; do not
                # move it while an older process may still have it open.
                current.symlink_to(previous[0].name, target_is_directory=True)
            else:
                current.mkdir(mode=0o700)
        run = current
        state = run / 'state'
        state.mkdir(mode=0o700, exist_ok=True)
        budget = state / 'dev-model-budget'
        budget.mkdir(mode=0o700, exist_ok=True)
        (budget / 'limit').write_text(str(args.max_model_calls))
        for name in ('workspace', 'outputs'):
            (run / name).mkdir(exist_ok=True)
        inbox = run / 'inbox'
        os.chdir(run / 'workspace')
        port = 0
    else:
        state = root / '.personal-ai'
        inbox = root / 'inbox'
    inbox.mkdir(exist_ok=True)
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
                listener.bind(('127.0.0.1', port))
                listener.listen()
            except OSError as error:
                sys.exit(f'无法绑定本地端口 {port}（{error.strerror}）。')
            port = listener.getsockname()[1]
            options = ['--state', str(state), '--port', str(port)]
            service_flags = []
            if run is not None:
                service_flags = [] if args.desktop_notifications else ['--quiet-desktop']
                if args.skill_install_root:
                    service_flags.extend(('--skill-install-root', str(args.skill_install_root)))
                (run / 'runtime.json').write_text(json.dumps({
                    'port': port, 'model_call_limit': args.max_model_calls,
                    'desktop_notifications': args.desktop_notifications,
                }, indent=2) + '\n')
                banner = f'开发验收目录（重启复用）：{run}，端口：{port}，模型请求上限：{args.max_model_calls}'
                if sys.stdout.isatty() and os.environ.get('TERM') != 'dumb':
                    print_terminal_block(banner, flush=True)
                else:
                    print(banner, flush=True)
            else:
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
        if args.desktop or (development and args.preview):
            from .preview import preview_server
            server, url = preview_server(root / 'frontend' / 'prototypes', state, port, mode='development' if development else 'daily', desktop=args.desktop)
            if not args.desktop:
                with server:
                    print(f'在本机浏览器打开以下临时链接（请勿分享），按 Ctrl+C 退出：\n{url}', flush=True)
                    server.serve_forever()
                return
            desktop_url_file = state / 'desktop-url'
            desktop_url_file.write_text(identity, encoding='utf-8')
            preview_thread = threading.Thread(target=server.serve_forever, name='outpost-preview', daemon=True)
            preview_thread.start()
            try:
                host = Path(__file__).resolve().with_name('linux_window.py')
                icon = root / 'frontend' / 'prototypes' / 'outpost.svg'
                with subprocess.Popen(['/usr/bin/python3', '-I', str(host), identity, str(state), str(icon)],
                                      stdin=subprocess.PIPE, start_new_session=True) as window:
                    try:
                        window.stdin.write((url + '\n').encode())
                        window.stdin.flush()
                        print('关闭窗口后继续后台工作。再次启动可唤醒，Ctrl+Q 完全退出。', flush=True)
                        if window.wait():
                            sys.exit('桌面窗口启动失败，请检查 GTK 3 和 WebKitGTK 4.0。')
                    finally:
                        if window.poll() is None:
                            window.terminate()
                            try:
                                window.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                window.kill()
            finally:
                server.shutdown()
                server.server_close()
                preview_thread.join(timeout=5)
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
    root = Path(sys.argv[1])
    main(root, sys.argv[3:], development=sys.argv[2] == 'dev')
