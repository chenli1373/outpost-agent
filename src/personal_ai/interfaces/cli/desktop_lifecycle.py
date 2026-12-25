"""Safely replace a previous Outpost desktop instance for one local installation."""

import json
import os
from pathlib import Path
import signal
from time import monotonic, sleep


def _cmdline(pid):
    try:
        return Path(f'/proc/{int(pid)}/cmdline').read_bytes().decode(errors='replace').replace('\\x00', ' ')
    except (FileNotFoundError, PermissionError, ValueError, OSError):
        return ''


def _stop(pid, description, timeout=5):
    try:
        os.kill(int(pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError, ValueError):
        return
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if not _cmdline(pid):
            return
        sleep(0.1)
    try:
        os.kill(int(pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, ValueError):
        return
    print(f'{description}未能正常退出，已强制清理。', file=os.sys.stderr)


def _matching_processes(root, state):
    root = str(Path(root).resolve())
    state = str(Path(state).resolve())
    launchers, windows = [], []
    for entry in Path('/proc').glob('[0-9]*'):
        try:
            pid = int(entry.name)
        except ValueError:
            continue
        if pid == os.getpid():
            continue
        command = _cmdline(pid)
        if 'linux_window.py' in command and state in command:
            windows.append(pid)
        if (('dev_launcher.py' in command or 'product_launcher.py' in command)
                and root in command and '--desktop' in command):
            launchers.append(pid)
    return launchers, windows


def cleanup_previous_window(state, root):
    """Stop only the previous desktop instance for this exact checkout/state.

    The process scan is a fallback for instances created before the lifecycle
    record existed; it still requires the exact state path and launcher/source
    path, so unrelated Outpost or GTK processes are not touched.
    """
    state = Path(state).resolve()
    root = Path(root).resolve()
    record_path = state / 'desktop-window.json'
    try:
        record = json.loads(record_path.read_text(encoding='utf-8'))
    except (FileNotFoundError, OSError, ValueError, TypeError):
        record = {}
    try:
        if (Path(record.get('root', '')).resolve() != root
                or Path(record.get('state', '')).resolve() != state):
            record = {}
    except (OSError, TypeError, ValueError):
        record = {}

    launchers, windows = _matching_processes(root, state)
    for value in (record.get('launcher_pid'),):
        try:
            pid = int(value)
        except (TypeError, ValueError):
            continue
        if pid not in launchers:
            launchers.append(pid)
    for value in (record.get('window_pid'),):
        try:
            pid = int(value)
        except (TypeError, ValueError):
            continue
        if pid not in windows:
            windows.append(pid)

    cleaned = False
    for pid in launchers:
        if pid != os.getpid():
            _stop(pid, '旧 Outpost 启动器')
            cleaned = True
    for pid in windows:
        if pid != os.getpid():
            _stop(pid, '旧 Outpost 桌面窗口')
            cleaned = True
    record_path.unlink(missing_ok=True)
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
        if (record.get('launcher_pid') == int(launcher_pid)
                and record.get('window_pid') == int(window_pid)):
            path.unlink()
    except (FileNotFoundError, OSError, ValueError, TypeError):
        pass


def cleanup_previous_runtime(state, root):
    """Stop a previous local runtime even when it was started without a desktop window."""
    state = Path(state).resolve()
    root = Path(root).resolve()
    pids = []
    for entry in Path('/proc').glob('[0-9]*'):
        try:
            pid = int(entry.name)
        except ValueError:
            continue
        if pid == os.getpid():
            continue
        command = _cmdline(pid)
        exact_state = str(state) in command
        exact_root_launcher = (('dev_launcher.py' in command or 'product_launcher.py' in command)
                               and str(root) in command and ' personal_ai ' not in command)
        if exact_state and ('-m personal_ai' in command or 'product_launcher.py' in command or 'dev_launcher.py' in command):
            pids.append(pid)
        elif exact_root_launcher:
            pids.append(pid)
    for pid in sorted(set(pids), reverse=True):
        _stop(pid, '旧 Outpost 运行时')
    return bool(pids)
