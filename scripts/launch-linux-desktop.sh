#!/usr/bin/env bash
set -u

root=$(dirname "$(readlink -f -- "${BASH_SOURCE[0]}")")/..
root=$(readlink -f -- "$root")
log=$(mktemp "${TMPDIR:-/tmp}/outpost-desktop-start-XXXXXX.log")
cleanup() { rm -f -- "$log"; }
trap cleanup EXIT

show_error() {
    local message=$1
    if command -v zenity >/dev/null 2>&1; then
        zenity --error --title='Outpost 无法启动' --width=440 --text="$message" >/dev/null 2>&1 || true
    elif command -v notify-send >/dev/null 2>&1; then
        notify-send --urgency=critical 'Outpost 无法启动' "$message" >/dev/null 2>&1 || true
    else
        printf 'Outpost 无法启动：%s\n' "$message" >&2
    fi
    exit 1
}

if [[ ! -x /usr/bin/python3 ]] || ! /usr/bin/python3 -I -c 'import gi; gi.require_version("Gtk", "3.0"); gi.require_version("WebKit2", "4.0")' >/dev/null 2>&1; then
    show_error '缺少 Linux 桌面运行组件。请安装 GTK 3 和 WebKitGTK 4.0 后再启动 Outpost。'
fi
if ! command -v uv >/dev/null 2>&1; then
    show_error '没有找到 uv。请先安装 uv，再从应用菜单启动 Outpost。'
fi
if [[ ! -x "$root/.venv/bin/python" || ! -x "$root/node_modules/.bin/node" ]]; then
    show_error 'Outpost 的本地运行环境还没有安装。请在项目目录运行 uv sync --locked 和 npm ci。'
fi
if [[ ! -f "$root/.env" ]]; then
    show_error '还没有找到 .env 配置文件。请先复制 .env.example 为 .env 并填入模型服务配置。'
fi

"$root/outpost.sh" --desktop "$@" >"$log" 2>&1
status=$?
if [[ $status -ne 0 ]]; then
    detail=$(tail -n 4 "$log" | tr '\n' ' ')
    show_error "本地服务没有启动。${detail:-请查看开发目录中的启动日志。}"
fi
exit 0
