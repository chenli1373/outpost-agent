import asyncio
from pathlib import Path

import pytest

from personal_ai.adapters.desktop import DesktopNotifications


def test_only_committed_outcomes_spawn_desktop_notifications(monkeypatch):
    async def check():
        desktop = DesktopNotifications(Path('/private/state'), 8765)
        calls = []

        async def send(task_id, title, command):
            calls.append((task_id, title, command))

        monkeypatch.setattr(desktop, '_send', send)
        monkeypatch.delenv('DBUS_SESSION_BUS_ADDRESS', raising=False)
        monkeypatch.delenv('XDG_SESSION_TYPE', raising=False)
        monkeypatch.delenv('DISPLAY', raising=False)
        desktop.finished({'task_id': 1, 'status': 'completed'})
        monkeypatch.setenv('DBUS_SESSION_BUS_ADDRESS', 'test')
        desktop.finished({'task_id': 2, 'status': 'cancelled'})
        desktop.finished({'task_id': 3, 'status': 'completed', 'reason': 'private content'})
        desktop.finished({'task_id': 4, 'status': 'awaiting_user'})
        await asyncio.gather(*desktop.jobs)
        assert calls == [(3, '任务已完成', 'runtime-show'), (4, '任务等待确认', 'runtime-chat')]
        await desktop.close()

    asyncio.run(check())


def test_notification_worker_exception_is_retrieved_and_logged(monkeypatch, caplog):
    async def check():
        desktop = DesktopNotifications(Path('/private/state'), 8765)
        async def fail(*_args):
            raise RuntimeError('private notification detail')
        monkeypatch.setattr(desktop, '_send', fail)
        monkeypatch.setenv('DBUS_SESSION_BUS_ADDRESS', 'test')
        desktop.finished({'task_id': 7, 'status': 'completed'})
        await asyncio.gather(*desktop.jobs, return_exceptions=True)
        await asyncio.sleep(0)
        assert not desktop.jobs
        assert not desktop.proactive_jobs
        assert '桌面通知后台任务失败 (RuntimeError)' in caplog.text
        assert 'private notification detail' not in caplog.text
        await desktop.close()

    with caplog.at_level('WARNING'):
        asyncio.run(check())


def test_x11_corner_card_is_available_without_dbus(monkeypatch):
    desktop = DesktopNotifications(Path('/private/state'), 8765)
    monkeypatch.delenv('DBUS_SESSION_BUS_ADDRESS', raising=False)
    monkeypatch.setenv('XDG_SESSION_TYPE', 'x11')
    monkeypatch.setenv('DISPLAY', ':0')
    assert desktop.available


def test_service_shutdown_allows_notification_worker_to_withdraw(monkeypatch):
    async def check():
        from types import SimpleNamespace

        started, stopped = asyncio.Event(), asyncio.Event()
        process = SimpleNamespace(returncode=None)

        def terminate():
            process.returncode = 0
            stopped.set()

        async def wait():
            await stopped.wait()
            return process.returncode

        async def spawn(*args, **kwargs):
            started.set()
            return process

        process.terminate = terminate
        process.wait = wait
        monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
        monkeypatch.setenv('DBUS_SESSION_BUS_ADDRESS', 'test')
        desktop = DesktopNotifications(Path('/private/state'), 8765)
        desktop.finished({'task_id': 3, 'status': 'completed'})
        await started.wait()
        await desktop.close()
        assert stopped.is_set()
        assert not desktop.jobs

    asyncio.run(check())


@pytest.mark.parametrize(('event', 'capabilities'), [
    ('expire', ['actions']), ('terminate', ['actions']), ('dismiss', ['actions']), ('click', ['actions']),
    ('terminate', []), ('dismiss', []), ('expire', []),
])
def test_notification_worker_acts_only_on_its_notification_and_closes_on_timeout(monkeypatch, event, capabilities):
    import sys
    from types import SimpleNamespace

    from personal_ai.adapters import desktop_worker

    calls = []
    callbacks = {}
    launched = []

    def call_sync(method, parameters, *_):
        calls.append((method, parameters))
        reply = {'GetCapabilities': (capabilities,), 'Notify': (7,), 'CloseNotification': ()}
        return SimpleNamespace(unpack=lambda: reply[method])

    proxy = SimpleNamespace(call_sync=call_sync,
                            connect=lambda _, callback: callbacks.update(signal=callback))

    def run():
        callbacks['signal'](proxy, None, 'ActionInvoked', SimpleNamespace(unpack=lambda: (8, 'default')))
        if event in ('expire', 'terminate'):
            assert callbacks[event]() is False
        else:
            name, values = ('NotificationClosed', (7, 2)) if event == 'dismiss' else ('ActionInvoked', (7, 'default'))
            callbacks['signal'](proxy, None, name, SimpleNamespace(unpack=lambda: values))
        assert calls[-1] == ('quit', None)

    gio = SimpleNamespace(DBusProxy=SimpleNamespace(new_for_bus_sync=lambda *_: proxy),
                          BusType=SimpleNamespace(SESSION=0), DBusProxyFlags=SimpleNamespace(NONE=0),
                          DBusCallFlags=SimpleNamespace(NONE=0))
    glib = SimpleNamespace(Variant=lambda signature, values: (signature, values), SOURCE_REMOVE=False,
                           PRIORITY_DEFAULT=0,
                           MainLoop=lambda: SimpleNamespace(run=run, quit=lambda: calls.append(('quit', None))),
                           unix_signal_add=lambda _, sig, callback: callbacks.update(terminate=callback),
                           timeout_add_seconds=lambda _, callback: callbacks.update(expire=callback))
    monkeypatch.setitem(sys.modules, 'gi.repository', SimpleNamespace(Gio=gio, GLib=glib))
    monkeypatch.setattr(sys, 'argv', ['worker', '任务等待确认', '19', '/python', '/state', '8765', 'runtime-chat'])
    monkeypatch.setattr(desktop_worker.shutil, 'which', lambda _: '/gnome-terminal')
    monkeypatch.setattr(desktop_worker.subprocess, 'Popen', launched.append)
    desktop_worker.main()

    notify, = [args[1] for method, args in calls if method == 'Notify']
    assert notify[5] == (['default', '查看任务'] if capabilities else [])
    assert ('quit', None) in calls
    assert [args for method, args in calls if method == 'CloseNotification'] == (
        [('(u)', (7,))] if event in ('expire', 'terminate') else [])
    assert [command[-2:] for command in launched] == ([['runtime-chat', '19']] if event == 'click' else [])


def test_x11_worker_shows_short_card_and_opens_the_selected_task(monkeypatch):
    import sys
    from types import SimpleNamespace

    from personal_ai.adapters import desktop_worker

    cards = []
    launched = []

    def show_card(title, body, open_item, timeout):
        cards.append((title, body, timeout))
        open_item()
        return True

    monkeypatch.setenv('XDG_SESSION_TYPE', 'x11')
    monkeypatch.setenv('DISPLAY', ':99')
    monkeypatch.setitem(sys.modules, 'gi.repository', SimpleNamespace(Gio=object(), GLib=object()))
    monkeypatch.setattr(sys, 'argv', ['worker', '任务已完成', '19', '/python', '/state', '8765', 'runtime-show'])
    monkeypatch.setattr(desktop_worker, 'show_corner_card', show_card)
    monkeypatch.setattr(desktop_worker.shutil, 'which', lambda _: '/gnome-terminal')
    monkeypatch.setattr(desktop_worker.subprocess, 'Popen', launched.append)

    desktop_worker.main()

    assert cards == [('任务已完成', '任务 #19', 6)]
    assert len(launched) == 1
    source = Path(desktop_worker.__file__).resolve().parents[2]
    assert launched[0][-11:] == [
        'env', f'PYTHONPATH={source}', '/python', '-m', 'personal_ai', '--state', '/state', '--port', '8765',
        'runtime-show', '19',
    ]


def test_user_activity_withdraws_running_proactive_worker_but_preserves_task_notification(monkeypatch):
    async def check():
        from types import SimpleNamespace

        workers = {}
        started = asyncio.Event()
        def process(command):
            stopped = asyncio.Event()
            worker = SimpleNamespace(returncode=None, stopped=stopped)
            def terminate():
                worker.returncode = 0
                stopped.set()
            async def wait():
                await stopped.wait()
                return worker.returncode
            worker.terminate = terminate
            worker.wait = wait
            workers[command] = worker
            return worker
        async def spawn(*args, **kwargs):
            worker = process(args[-1])
            if len(workers) == 2:
                started.set()
            return worker
        monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
        monkeypatch.setenv('DBUS_SESSION_BUS_ADDRESS', 'test')
        desktop = DesktopNotifications(Path('/private/state'), 8765)
        desktop.proactive(1)
        desktop.finished({'task_id': 2, 'status': 'completed'})
        await started.wait()
        proactive = tuple(desktop.proactive_jobs)
        desktop.withdraw_proactive()
        await asyncio.gather(*proactive, return_exceptions=True)
        assert workers['proactive-chat-open'].stopped.is_set()
        assert not workers['runtime-show'].stopped.is_set()
        assert not desktop.proactive_jobs
        await desktop.close()
    asyncio.run(check())


def test_withdrawal_during_worker_startup_reaps_process_and_repeated_withdrawal_preserves_cleanup(monkeypatch):
    async def check():
        from types import SimpleNamespace

        starting, release, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()
        cancelled_startup = []
        process = SimpleNamespace(returncode=None)
        def terminate():
            process.returncode = 0
            stopped.set()
        async def wait():
            await stopped.wait()
            return process.returncode
        async def spawn(*args, **kwargs):
            starting.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled_startup.append(True)
                raise
            return process
        process.terminate, process.wait = terminate, wait
        monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
        monkeypatch.setenv('DBUS_SESSION_BUS_ADDRESS', 'test')
        desktop = DesktopNotifications(Path('/private/state'), 8765)
        desktop.proactive(1)
        await starting.wait()
        desktop.withdraw_proactive()
        await asyncio.sleep(0)
        desktop.withdraw_proactive()
        closing = asyncio.create_task(desktop.close())
        await asyncio.sleep(0)
        release.set()
        await closing
        assert cancelled_startup == []
        assert stopped.is_set()
        assert not desktop.jobs
    asyncio.run(check())


def test_startup_withdrawal_reaps_a_real_child_process(monkeypatch):
    import sys

    async def check():
        original_spawn = asyncio.create_subprocess_exec
        created, release = asyncio.Event(), asyncio.Event()
        children = []
        async def delayed_spawn(*args, **kwargs):
            child = await original_spawn(sys.executable, '-c', 'import time; time.sleep(30)', **kwargs)
            children.append(child)
            created.set()
            await release.wait()
            return child
        monkeypatch.setattr(asyncio, 'create_subprocess_exec', delayed_spawn)
        monkeypatch.setenv('DBUS_SESSION_BUS_ADDRESS', 'test')
        desktop = DesktopNotifications(Path('/private/state'), 8765)
        try:
            async with asyncio.timeout(5):
                desktop.proactive(1)
                await created.wait()
                desktop.withdraw_proactive()
                await asyncio.sleep(0)
                desktop.withdraw_proactive()
                release.set()
                await desktop.close()
            assert len(children) == 1
            assert children[0].returncode is not None
            assert not desktop.jobs
        finally:
            release.set()
            for child in children:
                if child.returncode is None:
                    child.kill()
                await child.wait()
    asyncio.run(check())


def test_x11_worker_opens_desktop_workbench_task(monkeypatch, tmp_path):
    import sys
    from personal_ai.adapters import desktop_worker
    from types import SimpleNamespace

    cards = []
    launched = []
    url_file = tmp_path / 'desktop-url'
    url_file.write_text('org.outpost.development.apptest\n')

    def show_card(title, body, open_item, timeout):
        cards.append((title, body, timeout))
        open_item()
        return True

    monkeypatch.setenv('XDG_SESSION_TYPE', 'x11')
    monkeypatch.setenv('DISPLAY', ':99')
    monkeypatch.setitem(sys.modules, 'gi.repository', SimpleNamespace(Gio=object(), GLib=object()))
    monkeypatch.setattr(sys, 'argv', [
        'worker', '任务已完成', '19', '/python', '/state', '8765', 'runtime-show', str(url_file),
    ])
    monkeypatch.setattr(desktop_worker, 'show_corner_card', show_card)
    monkeypatch.setattr(desktop_worker.shutil, 'which', lambda name: '/usr/bin/gapplication' if name == 'gapplication' else None)
    monkeypatch.setattr(desktop_worker.subprocess, 'Popen', lambda command, **kwargs: launched.append(command))

    desktop_worker.main()

    assert cards == [('任务已完成', '任务 #19', 6)]
    assert launched == [[
        '/usr/bin/gapplication', 'action', 'org.outpost.development.apptest', 'task', "'19'",
    ]]
