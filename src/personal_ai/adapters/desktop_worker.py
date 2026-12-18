"""Run with Ubuntu's system Python to access the desktop session through GIO."""

import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys


def show_corner_card(title, body, open_item, timeout):
    import gi

    gi.require_version('Gtk', '3.0')
    gi.require_version('Gdk', '3.0')
    from gi.repository import Gdk, Gio, GLib, Gtk, Pango

    settings = Gio.SettingsSchemaSource.get_default().lookup('org.gnome.desktop.notifications', True)
    if settings and not Gio.Settings.new_full(settings, None, None).get_boolean('show-banners'):
        return False
    ready, _ = Gtk.init_check([])
    if not ready:
        return False
    display = Gdk.Display.get_default()
    monitor = display.get_primary_monitor() or display.get_monitor(0)
    area = monitor.get_workarea()

    window = Gtk.Window(type=Gtk.WindowType.POPUP)
    window.set_title('Personal AI')
    window.set_accept_focus(False)
    window.set_focus_on_map(False)
    window.set_type_hint(Gdk.WindowTypeHint.NOTIFICATION)
    width = min(320, area.width - 24)
    window.set_size_request(width, -1)
    provider = Gtk.CssProvider()
    provider.load_from_data(b'''
        window { background: #232831; color: #f1f3f6; border: 1px solid #424955; }
        .heading { color: #f1f3f6; }
        button label { color: #232831; }
        button { background: #e8edf5; }
        button:hover { background: #fff; }
        .meta { color: #bdc7d6; }
    ''')
    Gtk.StyleContext.add_provider_for_screen(window.get_screen(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    for side in ('top', 'bottom', 'start', 'end'):
        getattr(card, f'set_margin_{side}')(12)
    window.add(card)
    heading = Gtk.Label(label=title, xalign=0)
    heading.get_style_context().add_class('heading')
    heading.set_ellipsize(Pango.EllipsizeMode.END)
    emphasis = Pango.AttrList()
    emphasis.insert(Pango.attr_weight_new(Pango.Weight.BOLD))
    heading.set_attributes(emphasis)
    card.pack_start(heading, False, False, 0)
    meta = Gtk.Label(label=body, xalign=0)
    meta.get_style_context().add_class('meta')
    card.pack_start(meta, False, False, 0)

    actions = Gtk.Box(spacing=6, halign=Gtk.Align.END)
    card.pack_start(actions, False, False, 0)
    dismiss = Gtk.Button(label='关闭')
    dismiss.connect('clicked', lambda *_: window.destroy())
    actions.add(dismiss)
    if open_item:
        def open_details(*_):
            try:
                open_item()
            finally:
                window.destroy()

        show = Gtk.Button(label='查看详情')
        show.connect('clicked', open_details)
        actions.add(show)

    def close():
        window.destroy()
        return GLib.SOURCE_REMOVE

    window.connect('destroy', lambda *_: Gtk.main_quit())
    # GTK computes preferred size only after the child widgets are visible.
    card.show_all()
    _, size = window.get_preferred_size()
    window.move(area.x + area.width - max(width, size.width) - 12,
                area.y + area.height - size.height - 12)
    window.show()
    GLib.timeout_add_seconds(timeout, close)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, close)
    Gtk.main()
    return True


def main():
    from gi.repository import Gio, GLib

    title, number, python, state, port, command, *url_file = sys.argv[1:]
    ui_url_file = Path(url_file[0]) if url_file and url_file[0] else None
    item = '建议' if command == 'discovery-show' else '会话' if command == 'daily-chat' else '任务'
    if command == 'schedule-notice':
        item = '计划'
    terminal = None if command == 'schedule-notice' else shutil.which('gnome-terminal')
    firefox = shutil.which('firefox') if ui_url_file else None
    proactive = command == 'proactive-chat-open'
    detail = '' if proactive else f'{item} #{number}'

    def open_item():
        if firefox and ui_url_file:
            try:
                base = ui_url_file.read_text(encoding='utf-8').strip()
            except OSError:
                base = ''
            if base and command in {'runtime-show', 'runtime-chat', 'discovery-show'}:
                path, separator, fragment = base.partition('#')
                query_separator = '&' if '?' in path else '?'
                target = f'{path}{query_separator}task={number}' + (f'#{fragment}' if separator else '')
                subprocess.Popen([firefox, '--new-window', target],
                                 start_new_session=True)
                return
        if not terminal:
            return
        arguments = ['runtime-chat', '--workspace-chat', '--resume', f'proactive-chat:{number}'] if proactive else [command, number]
        subprocess.Popen([
            terminal, '--', 'bash', '-c', '"$@"\nread -r -p "按回车关闭"', 'personal-ai',
            'env', f'PYTHONPATH={Path(__file__).resolve().parents[2]}',
            python, '-m', 'personal_ai', '--state', state, '--port', port, *arguments,
        ])

    if os.getenv('XDG_SESSION_TYPE') == 'x11' and os.getenv('DISPLAY'):
        try:
            if show_corner_card(title, detail, open_item if (terminal or firefox) else None,
                                6 if title == '任务已完成' else 10):
                return
        except (ImportError, ValueError):
            pass

    interface = 'org.freedesktop.Notifications'
    proxy = Gio.DBusProxy.new_for_bus_sync(
        Gio.BusType.SESSION, Gio.DBusProxyFlags.NONE, None, interface,
        '/org/freedesktop/Notifications', interface, None,
    )
    loop = GLib.MainLoop()
    capabilities = proxy.call_sync('GetCapabilities', None, Gio.DBusCallFlags.NONE, 3000, None).unpack()[0]
    actions = ['default', f'查看{item}'] if (terminal or firefox) and 'actions' in capabilities else []
    withdraw = False

    def close_from_worker():
        nonlocal withdraw
        withdraw = True
        loop.quit()
        return GLib.SOURCE_REMOVE

    def on_signal(_proxy, _sender, name, parameters):
        values = parameters.unpack()
        if name == 'NotificationClosed' and values[0] == notification_id:
            loop.quit()
        if actions and name == 'ActionInvoked' and values == (notification_id, 'default'):
            open_item()
            loop.quit()

    proxy.connect('g-signal', on_signal)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, close_from_worker)
    notification_id = proxy.call_sync(
        'Notify', GLib.Variant('(susssasa{sv}i)', ('Personal AI', 0, '', title, detail, actions, {}, 120000)),
        Gio.DBusCallFlags.NONE, 3000, None,
    ).unpack()[0]
    GLib.timeout_add_seconds(120, close_from_worker)
    loop.run()
    if withdraw:
        # GNOME can keep notifications from generic sources after their sender exits.
        proxy.call_sync('CloseNotification', GLib.Variant('(u)', (notification_id,)),
                        Gio.DBusCallFlags.NONE, 3000, None)


if __name__ == '__main__':
    main()
