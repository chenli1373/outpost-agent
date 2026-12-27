"""Safely replace a previous Outpost desktop instance for one local installation."""

import json
import os
from pathlib import Path
import signal
import subprocess
import threading
from time import monotonic, sleep


def _cmdline(pid):
    try:
        data = Path(f'/proc/{pid}/cmdline').read_bytes().rstrip(b'\0')
        return os.fsdecode(data).split('\0') if data else []
    except OSError:
        return []


def _parent(pid):
    try:
        return int(Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return None


def _processes():
    for entry in Path('/proc').glob('[0-9]*'):
        pid = int(entry.name)
        if pid > 1 and pid != os.getpid():
            yield pid, _cmdline(pid)


def _stop(pid, command, description, timeout=5):
    if pid <= 1 or pid == os.getpid() or not command or _cmdline(pid) != command:
        return
    try:
        os.kill(pid, signal.SIGTERM)
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            if _cmdline(pid) != command:
                return
            sleep(0.1)
        if _cmdline(pid) == command:
            os.kill(pid, signal.SIGKILL)
            print(f'{description}未能正常退出，已强制清理。', file=os.sys.stderr)
    except ProcessLookupError:
        return


def cleanup_previous_runtime(state, root, *, launcher=None):
    """Identify the launcher through its own service, never by checkout alone."""
    state, root = str(Path(state).resolve()), str(Path(root).resolve())
    launcher = launcher or ['-P', '-m', 'personal_ai.interfaces.cli.product_launcher', root]
    found = False
    for pid, command in _processes():
        if (command[1:7] != ['-P', '-m', 'personal_ai', '--state', state, '--port']
                or command[8:11] != ['serve', '--work-rules-root', root]
                or command[-3] != '--launcher-fds'):
            continue
        found = True
        parent = _parent(pid)
        if parent and parent > 1 and parent != os.getpid():
            owner = _cmdline(parent)
            if owner[1:1 + len(launcher)] == launcher and owner[0] == command[0]:
                # Window teardown and service shutdown allow 5 and 20 seconds.
                _stop(parent, owner, '旧 Outpost 启动器', timeout=30)
        _stop(pid, command, '旧 Outpost 运行时', timeout=22)
    return found


def cleanup_previous_window(state, root):
    # A stale record alone is never evidence that a PID still belongs to us.
    state = Path(state).resolve()
    host = Path(root).resolve() / 'src/personal_ai/interfaces/cli/linux_window.py'
    cleaned = False
    for pid, command in _processes():
        if (command[1:3] == ['-I', str(host)] and command[4:5] == [str(state)]
                and command[3].startswith('org.outpost.')):
            _stop(pid, command, '旧 Outpost 桌面窗口')
            cleaned = True
    (state / 'desktop-window.json').unlink(missing_ok=True)
    return cleaned


def write_window_record(state, root, identity, launcher_pid, window_pid):
    state = Path(state)
    path = state / 'desktop-window.json'
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    temporary.write_text(json.dumps({
        'root': str(Path(root).resolve()),
        'state': str(state.resolve()),
        'identity': identity,
        'launcher_pid': int(launcher_pid),
        'window_pid': int(window_pid),
    }, ensure_ascii=False) + '\n', encoding='utf-8')
    temporary.replace(path)


def remove_window_record(state, launcher_pid, window_pid):
    path = Path(state) / 'desktop-window.json'
    try:
        record = json.loads(path.read_text(encoding='utf-8'))
        if (isinstance(record, dict) and record.get('launcher_pid') == int(launcher_pid)
                and record.get('window_pid') == int(window_pid)):
            path.unlink()
    except (FileNotFoundError, OSError, ValueError, TypeError):
        pass


def run_desktop(server, url, state, root, identity):
    """Serve the bridge for exactly the lifetime of the desktop host."""
    marker = state / 'desktop-url'
    host = root / 'src/personal_ai/interfaces/cli/linux_window.py'
    icon = root / 'frontend/workbench/outpost.svg'
    thread = threading.Thread(target=server.serve_forever, name='outpost-desktop', daemon=True)
    with server:
        thread.start()
        try:
            marker.write_text(identity, encoding='utf-8')
            with subprocess.Popen(['/usr/bin/python3', '-I', str(host), identity, str(state), str(icon)],
                                  stdin=subprocess.PIPE, start_new_session=True) as window:
                try:
                    write_window_record(state, root, identity, os.getpid(), window.pid)
                    window.stdin.write((url + '\n').encode())
                    window.stdin.flush()
                    print('关闭窗口后继续后台工作。再次启动会清理旧窗口并加载当前代码，Ctrl+Q 完全退出。', flush=True)
                    if window.wait():
                        raise SystemExit('桌面窗口启动失败，请检查 GTK 3 和 WebKitGTK 4.0。')
                finally:
                    if window.poll() is None:
                        window.terminate()
                        try:
                            window.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            window.kill()
                    remove_window_record(state, os.getpid(), window.pid)
        finally:
            server.shutdown()
            thread.join()
            marker.unlink(missing_ok=True)
