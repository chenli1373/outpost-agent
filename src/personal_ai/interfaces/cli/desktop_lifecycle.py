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


def cleanup_previous_window(state, root):
    """Stop only the previous window recorded for this exact checkout/state."""
    record_path = Path(state) / 'desktop-window.json'
    try:
        record = json.loads(record_path.read_text(encoding='utf-8'))
    except (FileNotFoundError, OSError, ValueError, TypeError):
        return False
    try:
        recorded_root = Path(record.get('root', '')).resolve()
        recorded_state = Path(record.get('state', '')).resolve()
    except (OSError, TypeError, ValueError):
        record_path.unlink(missing_ok=True)
        return False
    state = Path(state).resolve()
    root = Path(root).resolve()
    if recorded_root != root or recorded_state != state:
        return False

    cleaned = False
    launcher_pid = record.get('launcher_pid')
    try:
        launcher_pid = int(launcher_pid)
    except (TypeError, ValueError):
        launcher_pid = None
    if launcher_pid and launcher_pid != os.getpid():
        command = _cmdline(launcher_pid)
        if (('dev_launcher.py' in command or 'product_launcher.py' in command)
                and str(root) in command):
            _stop(launcher_pid, '旧 Outpost 启动器')
            cleaned = True

    window_pid = record.get('window_pid')
    try:
        window_pid = int(window_pid)
    except (TypeError, ValueError):
        window_pid = None
    if window_pid and window_pid != os.getpid():
        command = _cmdline(window_pid)
        if 'linux_window.py' in command and str(state) in command:
            _stop(window_pid, '旧 Outpost 桌面窗口')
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
