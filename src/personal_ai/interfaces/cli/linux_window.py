"""Linux application host. Runs under the system Python with GObject introspection."""
import hmac
import json
import stat
import time
import os
from pathlib import Path
import signal
import sys
from tempfile import NamedTemporaryFile

import gi

gi.require_version('Gdk', '3.0')
gi.require_version('Gtk', '3.0')
gi.require_version('WebKit2', '4.0')
from gi.repository import Gdk, Gio, GLib, Gtk, WebKit2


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
        /* Continue the workbench surface behind the native window controls. */
        .outpost-titlebar, .outpost-titlebar.titlebar {
            min-height: 44px;
            background-image: none;
            background-color: @theme_bg_color;
            color: @theme_fg_color;
            border-bottom: 1px solid alpha(@theme_fg_color, 0.09);
            box-shadow: none;
        }
        .outpost-titlebar.light { background-color: #f1f4f8; color: #192333; }
        .outpost-titlebar.dark { background-color: #191c22; color: #eef1f7; }
        .outpost-titlebar:backdrop {
            color: alpha(@theme_fg_color, 0.75);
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

    def window_state(_, message):
        try:
            data = json.loads(message.get_js_value().to_string())
        except (TypeError, ValueError):
            return
        if not isinstance(data, dict):
            return
        title = str(data.get('title') or 'Outpost')[:80]
        bar.set_title(title)
        # The native frame identifies the application only. Workspace context
        # belongs to the web toolbar below, so it is not duplicated here.
        bar.set_subtitle(None)
        theme = data.get('theme')
        if theme in {'light', 'dark'}:
            # This is an application-local preference; it does not change the
            # user's global GTK theme. It keeps the native titlebar aligned
            # with the WebKit workbench when the user explicitly selects a mode.
            style = bar.get_style_context()
            if not style.has_class(theme):
                style.remove_class('dark' if theme == 'light' else 'light')
                style.add_class(theme)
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

    def selected_files(paths, point=None):
        # WebKit 的 File 不暴露原路径。只为 GTK 原生选择事件签发逐文件凭据，页面不能自行指定路径。
        if view.get_uri() != url:
            return
        try:
            secret = (Path(state) / 'api.token').read_bytes()
            expires = int(time.time()) + 1800
            files = []
            for name in paths:
                file = Path(name)
                info = file.lstat()
                if (not stat.S_ISREG(info.st_mode) or not file.is_absolute() or file.resolve() != file
                        or not 0 < info.st_size <= 64 * 1024**2):
                    raise ValueError
                identity = ['desktop-file-v1', str(file), expires, info.st_dev, info.st_ino,
                            info.st_size, info.st_mtime_ns, info.st_ctime_ns]
                proof = hmac.digest(secret, json.dumps(identity).encode(), 'sha256').hex()
                files.append(dict(path=str(file), name=file.name, expires=expires, proof=proof))
            evaluate('acceptDesktopFiles(' + json.dumps(files) + ',' + json.dumps(point) + ')')
        except (ValueError, OSError, TypeError, RuntimeError):
            evaluate("document.querySelector('#notice').textContent='请选择本机非空普通文件，单个文件不超过 64 MB。'")

    def pick_files(*_):
        if view.get_uri() != url:
            return
        dialog = Gtk.FileChooserNative.new('引用文件', window, Gtk.FileChooserAction.OPEN, '引用', '取消')
        dialog.set_select_multiple(True)
        dialog.set_local_only(True)
        try:
            if dialog.run() == Gtk.ResponseType.ACCEPT:
                selected_files(dialog.get_filenames())
        finally:
            dialog.destroy()

    # 持有原生上下文，直至异步数据回调；不依赖 GI 临时包装对象上的属性。
    pending_drop = None

    def drop_files(widget, context, x, y, when):
        nonlocal pending_drop
        target = Gdk.Atom.intern('text/uri-list', False)
        if target not in context.list_targets():
            return False
        pending_drop = (context, (x, y))
        widget.drag_get_data(context, target, when)
        return True

    def receive_drop(widget, context, x, y, selection, info, when):
        nonlocal pending_drop
        if not pending_drop or pending_drop[0] != context or selection.get_target().name() != 'text/uri-list':
            return
        point = pending_drop[1]
        pending_drop = None
        widget.stop_emission_by_name('drag-data-received')
        paths = [Gio.File.new_for_uri(uri).get_path() for uri in selection.get_uris() or ()]
        Gtk.drag_finish(context, bool(paths), False, when)
        if paths:
            selected_files(paths, point)

    manager.register_script_message_handler('pickFiles')
    manager.connect('script-message-received::pickFiles', pick_files)
    view.connect('drag-drop', drop_files)
    view.connect('drag-data-received', receive_drop)

    def decide(_, decision, kind):
        if kind == WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION:
            decision.ignore()
            return True
        if kind == WebKit2.PolicyDecisionType.NAVIGATION_ACTION:
            request = decision.get_navigation_action().get_request()
            target = request.get_uri()
            is_local_preview = target.startswith(('blob:', 'data:'))
            # WebKitGTK 4.0 does not expose an iframe's name reliably in the
            # policy callback. The desktop page itself is always HTTP; blob/data
            # navigations therefore identify the local PDF/HTML preview resource.
            if target != url and not is_local_preview:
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

    def script_dialog(_, request):
        # WebKit 默认标题包含完整页面地址（含本地连接凭据）。不让地址进入窗口标题。
        kind = request.get_dialog_type()
        confirm = kind == WebKit2.ScriptDialogType.CONFIRM
        if kind != WebKit2.ScriptDialogType.ALERT and not confirm:
            return True  # 工作台不使用文本提示或离开页面确认，默认拒绝。
        dialog = Gtk.MessageDialog(transient_for=window, modal=True, destroy_with_parent=True,
                                   message_type=Gtk.MessageType.QUESTION if confirm else Gtk.MessageType.INFO,
                                   buttons=Gtk.ButtonsType.NONE, text=request.get_message())
        dialog.set_title('Outpost')
        if confirm:
            dialog.add_button('取消', Gtk.ResponseType.CANCEL)
        dialog.add_button('确定', Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.CANCEL if confirm else Gtk.ResponseType.OK)
        try:
            response = dialog.run()
            if confirm:
                request.confirm_set_confirmed(response == Gtk.ResponseType.OK)
        finally:
            dialog.destroy()
        return True

    view.connect('script-dialog', script_dialog)
    view.get_context().connect('download-started', download_started)
    view.connect('decide-policy', decide)
    window.connect('delete-event', hide)
    window.connect('configure-event', configure)
    app.connect('activate', lambda *_: window.present())
    action('daily', '主会话', lambda: evaluate("setArea('daily')"), '<Primary>1')
    action('companion', '主动聊天', lambda: evaluate("setArea('proactive')"), '<Primary>2')
    for value, label in [('system', '跟随系统'), ('light', '浅色'), ('dark', '深色')]:
        item = Gio.SimpleAction.new('theme-' + value, None)
        item.connect('activate', lambda *_, mode=value: evaluate(f"$('#theme').value='{mode}'; theme(); saveDesktop();"))
        app.add_action(item)
        menu.append('外观 · ' + label, 'app.theme-' + value)
    task = Gio.SimpleAction.new_stateful('task', GLib.VariantType.new('s'), GLib.Variant('b', False))

    def visibility(*_):
        surface = window.get_window()
        visible = window.get_visible() and surface is not None and not surface.get_state() & Gdk.WindowState.ICONIFIED
        task.set_state(GLib.Variant('b', visible))

    window.connect('map', visibility)
    window.connect('hide', visibility)
    window.connect('window-state-event', visibility)

    def show_task(_, number):
        window.present()
        value = number.get_string()
        parts = value.split(':')
        if len(parts) <= 2 and all(v.isascii() and v.isdigit() and 0 < len(v) <= 16 for v in parts):
            evaluate('openDesktopWork(' + json.dumps(value) + ')')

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
