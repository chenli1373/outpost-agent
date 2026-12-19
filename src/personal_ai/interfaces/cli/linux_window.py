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

    # Keep the desktop shell native. WebKit is used only for the conversation
    # surface; navigation and window-level affordances are GTK widgets.
    shell = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
    sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    sidebar.set_size_request(238, -1)
    sidebar.get_style_context().add_class('outpost-sidebar')
    brand = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=9)
    brand.set_margin_start(16); brand.set_margin_end(14); brand.set_margin_top(14); brand.set_margin_bottom(13)
    mark = Gtk.Label(label='O')
    mark.get_style_context().add_class('outpost-mark')
    brand.pack_start(mark, False, False, 0)
    brand_title = Gtk.Label(label='Outpost')
    brand_title.set_xalign(0)
    brand_title.get_style_context().add_class('outpost-brand-title')
    brand.pack_start(brand_title, True, True, 0)
    brand_scope = Gtk.Label(label='工作台')
    brand_scope.get_style_context().add_class('outpost-brand-scope')
    brand.pack_end(brand_scope, False, False, 0)
    sidebar.pack_start(brand, False, False, 0)
    divider = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
    sidebar.pack_start(divider, False, False, 0)

    section = Gtk.Label(label='空间')
    section.set_xalign(0)
    section.set_margin_start(18); section.set_margin_top(18); section.set_margin_bottom(6)
    section.get_style_context().add_class('outpost-section')
    sidebar.pack_start(section, False, False, 0)
    daily_button = Gtk.Button(label='日常聊天')
    work_button = Gtk.Button(label='工作任务')
    for item, label in ((daily_button, '日常聊天'), (work_button, '工作任务')):
        item.set_halign(Gtk.Align.FILL)
        item.set_margin_start(10); item.set_margin_end(10); item.set_margin_bottom(3)
        item.set_relief(Gtk.ReliefStyle.NONE)
        item.set_tooltip_text('切换到' + label)
        item.get_accessible().set_name(label)
        item.get_style_context().add_class('outpost-space-button')
        sidebar.pack_start(item, False, False, 0)
    sidebar.pack_end(Gtk.Label(label='本地运行 · Outpost'), False, False, 14)

    shell.pack_start(sidebar, False, False, 0)
    shell.pack_start(view, True, True, 0)
    window.add(shell)

    provider = Gtk.CssProvider()
    provider.load_from_data(b"""
        .outpost-sidebar { background: #f5f5f7; border-right: 1px solid #d9d9de; }
        .outpost-mark { background: #1d1d1f; color: #ffffff; border-radius: 7px; padding: 3px 8px; font-weight: 700; }
        .outpost-brand-title { color: #1d1d1f; font-size: 14px; font-weight: 700; }
        .outpost-brand-scope { color: #6e6e73; font-size: 11px; }
        .outpost-section { color: #6e6e73; font-size: 11px; font-weight: 700; }
        .outpost-space-button { padding: 10px 12px; border-radius: 9px; background: transparent; color: #1d1d1f; font-size: 14px; }
        .outpost-space-button:hover { background: #e9e9ed; }
        .outpost-space-button.active { background: #dedee3; font-weight: 700; }
    """)
    Gtk.StyleContext.add_provider_for_screen(window.get_screen(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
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
    window.set_titlebar(bar)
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
        mark_space(data.get('area'))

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

    def choose_space(value):
        evaluate("setArea('" + value + "')")

    daily_button.connect('clicked', lambda *_: choose_space('daily'))
    work_button.connect('clicked', lambda *_: choose_space('work'))

    def mark_space(value):
        for button, name in ((daily_button, 'daily'), (work_button, 'work')):
            context = button.get_style_context()
            context.remove_class('active')
            if value == name:
                context.add_class('active')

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
