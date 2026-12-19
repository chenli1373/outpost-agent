"""Linux application host. Runs under the system Python with GObject introspection."""
import json
import os
from pathlib import Path
import signal
import sys
from tempfile import NamedTemporaryFile

import gi

gi.require_version('Gtk', '3.0')
gi.require_version('WebKit2', '4.0')
from gi.repository import Gio, GLib, Gtk, WebKit2


def save(path, data):
    with NamedTemporaryFile(dir=path.parent, delete=False, mode='w') as stream:
        json.dump(data, stream, ensure_ascii=False)
    os.replace(stream.name, path)


def main():
    identity, state, *icon_args = sys.argv[1:]
    GLib.set_application_name('Outpost')
    settings = Gtk.Settings.get_default()
    app = Gtk.Application(application_id=identity)
    app.register(None)
    if app.get_is_remote():
        app.activate()
        return 0
    path = Path(state) / 'window.json'
    url = sys.stdin.readline().strip()
    if not url.startswith('http://127.0.0.1:'):
        return 1
    try:
        geometry = json.loads(path.read_text())
    except (OSError, ValueError):
        geometry = {}
    window = Gtk.ApplicationWindow(application=app, title='Outpost')
    window.get_style_context().add_class('outpost-window')
    icon = Path(icon_args[0]) if icon_args else None
    if icon and icon.is_file():
        window.set_icon_from_file(str(icon))
    else:
        window.set_icon_name('user-available-symbolic')
    window.set_default_size(*geometry.get('size', (1170, 790)))
    if 'position' in geometry:
        x, y = geometry['position']
        display = window.get_display()
        for i in range(display.get_n_monitors()):
            rect = display.get_monitor(i).get_workarea()
            if rect.x <= x < rect.x + rect.width - 80 and rect.y <= y < rect.y + rect.height - 40:
                window.move(x, y)
                break
    if geometry.get('maximized'):
        window.maximize()
    view = WebKit2.WebView.new_with_context(WebKit2.WebContext.new_ephemeral())
    view.get_settings().set_enable_html5_local_storage(False)
    view.set_is_muted(True)
    window.add(view)
    history = path.with_name('desktop-conversations.json')
    manager = view.get_user_content_manager()

    def snapshot(_, message):
        raw = message.get_js_value().to_string()
        try:
            data = json.loads(raw)
            if isinstance(data, dict) and data.get('schema') == 1:
                save(history, data)
        except (OSError, ValueError):
            evaluate("document.querySelector('#notice').textContent='暂时无法在本机保存对话，请保留当前窗口。'")

    manager.connect('script-message-received::sessionState', snapshot)
    manager.register_script_message_handler('sessionState')

    def bootstrap(*_):
        if view.get_uri() != url:
            return
        try:
            initial = json.loads(history.read_text())
            if initial.get('schema') != 1 or not initial.get('threads'):
                raise ValueError
        except FileNotFoundError:
            initial = None
        except (OSError, ValueError, AttributeError):
            evaluate("document.querySelector('#notice').textContent='暂时无法恢复本机对话，已保留原记录。'")
            return
        evaluate('restoreDesktop(' + json.dumps(initial) + ')')

    manager.register_script_message_handler('loadSession')
    manager.connect('script-message-received::loadSession', bootstrap)
    bar = Gtk.HeaderBar(title='Outpost', show_close_button=True)
    bar.get_style_context().add_class('outpost-titlebar')
    window.set_titlebar(bar)


    provider = Gtk.CssProvider()
    provider.load_from_data(b"""
        /* Use the user's GTK theme for the window shell. Outpost only owns
           the feedback of its own toolbar buttons. */
        .outpost-titlebar, .outpost-titlebar.titlebar {
            background-color: @theme_bg_color;
            color: @theme_fg_color;
            border-bottom: 1px solid @borders;
            box-shadow: none;
        }
        .outpost-titlebar:backdrop {
            background-color: @theme_bg_color;
            color: @theme_fg_color;
        }
        .outpost-titlebar button, .outpost-titlebar button.flat {
            min-width: 32px;
            min-height: 32px;
            padding: 5px;
            border: 0;
            border-radius: 8px;
            background-color: transparent;
            color: @theme_fg_color;
            box-shadow: none;
        }
        .outpost-titlebar button:hover, .outpost-titlebar button.flat:hover {
            background-color: alpha(@theme_fg_color, 0.08);
        }
        .outpost-titlebar button:active, .outpost-titlebar button:checked,
        .outpost-titlebar button:focus, .outpost-titlebar button.flat:active,
        .outpost-titlebar button.flat:checked, .outpost-titlebar button.flat:focus {
            background-color: alpha(@theme_fg_color, 0.14);
        }
    """)
    Gtk.StyleContext.add_provider_for_screen(window.get_screen(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    bar.get_style_context().add_provider(provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    menu = Gio.Menu()
    for icon, label, selector in [('sidebar-show-symbolic', '会话导航', '#menu'),
                                  ('system-search-symbolic', '查找对话与工作', '#searchButton')]:
        button = Gtk.Button.new_from_icon_name(icon, Gtk.IconSize.BUTTON)
        button.set_tooltip_text(label)
        button.get_accessible().set_name(label)
        button.connect('clicked', lambda _, target=selector: evaluate(f"document.querySelector('{target}').click()"))
        bar.pack_start(button)
    menu_button = Gtk.MenuButton()
    menu_button.set_image(Gtk.Image.new_from_icon_name('open-menu-symbolic', Gtk.IconSize.BUTTON))
    menu_button.set_tooltip_text('应用菜单')
    menu_button.set_menu_model(menu)
    bar.pack_end(menu_button)

    def window_state(_, message):
        try:
            data = json.loads(message.get_js_value().to_string())
        except (TypeError, ValueError):
            return
        if not isinstance(data, dict):
            return
        title = str(data.get('title') or 'Outpost')[:80]
        subtitle = str(data.get('subtitle') or '')[:80]
        bar.set_title(title)
        bar.set_subtitle(subtitle or None)
        theme = data.get('theme')
        if theme in {'light', 'dark'}:
            # This is an application-local preference; it does not change the
            # user's global GTK theme. It keeps the native titlebar aligned
            # with the WebKit workbench when the user explicitly selects a mode.
            settings.set_property('gtk-application-prefer-dark-theme', theme == 'dark')

    manager.register_script_message_handler('windowState')
    manager.connect('script-message-received::windowState', window_state)

    def action(name, text, callback, shortcut):
        item = Gio.SimpleAction.new(name, None)
        item.connect('activate', lambda *_: callback())
        app.add_action(item)
        app.set_accels_for_action('app.' + name, [shortcut])
        menu.append(text, 'app.' + name)

    def hide(*_):
        window.hide()
        return True

    def configure(*_):
        if not window.is_maximized():
            geometry.update(size=list(window.get_size()), position=list(window.get_position()))

    def shutdown(*_):
        geometry['maximized'] = window.is_maximized()
        save(path, geometry)
        app.quit()
        return False

    def evaluate(script):
        view.run_javascript(script, None, None, None)

    def decide(_, decision, kind):
        if kind == WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION or (
                kind == WebKit2.PolicyDecisionType.NAVIGATION_ACTION and
                decision.get_navigation_action().get_request().get_uri() != url):
            decision.ignore()
            return True
        return False

    def download_started(_, download):
        def choose_destination(item, name):
            dialog = Gtk.FileChooserNative.new('保存工作成果', window, Gtk.FileChooserAction.SAVE, '保存', '取消')
            dialog.set_do_overwrite_confirmation(True)
            dialog.set_current_name(Path(name).name)
            if dialog.run() == Gtk.ResponseType.ACCEPT:
                item.set_allow_overwrite(True)
                item.set_destination(Path(dialog.get_filename()).as_uri())
            else:
                item.cancel()
            dialog.destroy()
            return True

        download.connect('decide-destination', choose_destination)

    view.get_context().connect('download-started', download_started)
    view.connect('decide-policy', decide)
    window.connect('delete-event', hide)
    window.connect('configure-event', configure)
    app.connect('activate', lambda *_: window.present())
    action('daily', '日常聊天', lambda: evaluate("setArea('daily')"), '<Primary>1')
    action('work', '工作任务', lambda: evaluate("setArea('work')"), '<Primary>2')
    for value, label in [('system', '跟随系统'), ('light', '浅色'), ('dark', '深色')]:
        item = Gio.SimpleAction.new('theme-' + value, None)
        item.connect('activate', lambda *_, mode=value: evaluate(f"$('#theme').value='{mode}'; theme(); saveDesktop();"))
        app.add_action(item)
        menu.append('外观 · ' + label, 'app.theme-' + value)
    task = Gio.SimpleAction.new('task', GLib.VariantType.new('s'))

    def show_task(_, number):
        window.present()
        value = number.get_string()
        if value.isascii() and value.isdigit():
            evaluate(f"pollActivity().then(()=>{{const row=lastActivityTasks.find(t=>String(t.id)==='{value}'); if(row) openTask(row);}})")

    task.connect('activate', show_task)
    app.add_action(task)
    action('hide', '隐藏窗口，继续后台工作', hide, '<Primary>w')
    def quit_app():
        evaluate('saveDesktop(true)')
        GLib.timeout_add(250, shutdown)

    action('quit', '完全退出 Outpost', quit_app, '<Primary>q')
    for signum in (signal.SIGINT, signal.SIGTERM):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signum, shutdown)
    GLib.io_add_watch(sys.stdin, GLib.IO_HUP, shutdown)
    window.show_all()
    view.load_uri(url)
    return app.run([identity])


if __name__ == '__main__':
    sys.exit(main())
